"""main.py — Daksh Grand Earn Bot
================================
Telegram earning bot with Flask API backend.
Runs on Render with MongoDB as the database.
Uses pyTelegramBotAPI (telebot) for Telegram integration.

Environment Variables Required:
    BOT_TOKEN        : Telegram Bot Token
    MONGO_URI        : MongoDB connection string
    ADMIN_ID         : Telegram user ID of the admin
    BOT_USERNAME     : Bot username (without @)
    RENDER_URL       : Render deploy URL (for uptime ping)
    FRONTEND_URL     : Frontend GitHub Pages URL
    ADMIN_TOKEN      : Secret token for Admin Panel API
    REFERRAL_ACTIVE  : "true" = referrals required for withdraw (default)
                       "false" = referral check bypassed
    LOTTERY_CHANNEL  : (optional) Channel username/ID for auto-draw announcements
                       e.g. "@MyChannel" or "-100xxxxxxxxx"
"""

import hmac
import hashlib
import ipaddress
import json
import logging
import math
import os
import random
import re
import secrets
import time
import threading
from datetime import date, datetime, timedelta
from threading import Thread
from urllib.parse import parse_qsl, quote

# BUG FIX: Timezone explicitly UTC set karo — server local timezone se date mismatch hoti thi
os.environ.setdefault("TZ", "UTC")
try:
    time.tzset()
except AttributeError:
    pass  # Windows pe tzset nahi hota — Render (Linux) pe kaam karega

import psutil
import pymongo
import requests as req_lib
from flask import Flask, jsonify, request
from flask_cors import CORS
from telebot import types
import telebot


# ============================================================
# 1. LOGGING SETUP
# ============================================================

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(message)s",
)
logger = logging.getLogger(__name__)


# ============================================================
# 2. ENVIRONMENT VARIABLES
# ============================================================

BOT_TOKEN         = (os.getenv("BOT_TOKEN")         or "").strip()
MONGO_URI         = (os.getenv("MONGO_URI")          or "").strip()
ADMIN_ID_STR      = (os.getenv("ADMIN_ID")           or "").strip()
BOT_USERNAME      = (os.getenv("BOT_USERNAME")       or "YourBotUsername").strip()
RENDER_URL        = (os.getenv("RENDER_URL")         or "").strip()
FRONTEND_URL      = (os.getenv("FRONTEND_URL")       or "https://sahdakshsanoj-byte.github.io").strip()
ADMIN_TOKEN       = (os.getenv("ADMIN_TOKEN")        or "").strip()
MOD_TOKEN         = (os.getenv("MOD_TOKEN")          or "").strip()
MONETAG_API_TOKEN = (os.getenv("MONETAG_API_TOKEN")  or "").strip()  # Monetag publisher API token

# Referral Lock — Render dashboard mein set karo: REFERRAL_ACTIVE = false → bypass referral check
# Default: true (5 referrals required before withdrawal)
REFERRAL_ACTIVE = os.getenv("REFERRAL_ACTIVE", "true").strip().lower() == "true"

# Lottery Channel — optional: set to a channel username/ID for auto-draw announcements
LOTTERY_CHANNEL = (os.getenv("LOTTERY_CHANNEL") or "").strip()

if not BOT_TOKEN:
    raise EnvironmentError("FATAL: BOT_TOKEN environment variable is not set!")
if not MONGO_URI:
    raise EnvironmentError("FATAL: MONGO_URI environment variable is not set!")
if not ADMIN_ID_STR:
    raise EnvironmentError("FATAL: ADMIN_ID environment variable is not set!")

try:
    ADMIN_ID = int(ADMIN_ID_STR)
except ValueError as exc:
    raise EnvironmentError(
        f"FATAL: ADMIN_ID '{ADMIN_ID_STR}' is not a valid integer!"
    ) from exc


# ============================================================
# 3. DATABASE CONNECTION
# ============================================================

try:
    client = pymongo.MongoClient(
        MONGO_URI,
        maxPoolSize=50,
        serverSelectionTimeoutMS=5000,
        w=1,
    )
    db = client["earning_bot_db"]

    users_col                 = db["users"]
    withdrawals_col           = db["withdrawals"]
    rate_col                  = db["rate_limits"]
    config_col                = db["config"]
    sponsor_clicks_col        = db["sponsor_clicks"]
    promos_col                = db["promos"]
    support_messages_col      = db["support_messages"]
    ad_reward_tokens_col      = db["ad_reward_tokens"]
    code_filter_rules_col     = db["code_filter_rules"]
    group_code_violations_col = db["group_code_violations"]
    promo_tasks_col               = db["promo_tasks"]
    lottery_col                   = db["lottery"]
    bomb_box_col                  = db["bomb_box_games"]
    referral_commissions_col      = db["referral_commissions"]
    vip_tasks_col                 = db["vip_tasks"]        # VIP-only tasks (new)
    rupee_withdrawals_col         = db["rupee_withdrawals"]  # Rupee withdrawals
    deposit_requests_col          = db["deposit_requests"]   # Add Balance (Entry Wallet) requests
    tournaments_col               = db["tournaments"]
    tournament_registrations_col  = db["tournament_registrations"]
    tournament_winners_col        = db["tournament_winners"]
    prize_payouts_col             = db["prize_payouts"]   # /payprize se diye gaye ₹ prizes ka record
    tournament_rounds_col         = db["tournament_rounds"]   # Rounds per tournament
    tournament_results_col        = db["tournament_results"]  # Per-round team results

    try:
        rate_col.create_index("expires_at", expireAfterSeconds=0)
        ad_reward_tokens_col.create_index("expires_at", expireAfterSeconds=0)
        logger.info("TTL index ensured on rate_limits.expires_at")
    except Exception as idx_err:
        logger.warning("TTL index creation skipped (may already exist): %s", idx_err)

    _idx_opts = {"background": True}
    try:
        users_col.create_index("user_id", unique=True, **_idx_opts)
        users_col.create_index("referred_by", **_idx_opts)
        users_col.create_index("coins", **_idx_opts)
        users_col.create_index("ip", sparse=True, **_idx_opts)
        users_col.create_index("fingerprint", sparse=True, **_idx_opts)
        users_col.create_index("blocked", sparse=True, **_idx_opts)
        users_col.create_index("last_claim_ts", sparse=True, **_idx_opts)
        users_col.create_index("mining_start_time", sparse=True, **_idx_opts)
        users_col.create_index("joined", **_idx_opts)
        withdrawals_col.create_index("user_id", **_idx_opts)
        withdrawals_col.create_index("status", **_idx_opts)
        promos_col.create_index("code", unique=True, **_idx_opts)
        support_messages_col.create_index("user_id", **_idx_opts)
        support_messages_col.create_index("created_at", **_idx_opts)
        code_filter_rules_col.create_index("pattern", unique=True, **_idx_opts)
        group_code_violations_col.create_index(
            [("chat_id", 1), ("user_id", 1)], unique=True, **_idx_opts
        )
        promo_tasks_col.create_index("task_id", unique=True, **_idx_opts)
        vip_tasks_col.create_index("task_id", unique=True, **_idx_opts)   # VIP tasks index
        rupee_withdrawals_col.create_index("user_id", **_idx_opts)
        rupee_withdrawals_col.create_index("status", **_idx_opts)
        deposit_requests_col.create_index("utr", unique=True)   # ek UTR sirf ek baar
        deposit_requests_col.create_index("req_id", unique=True)
        deposit_requests_col.create_index([("user_id", 1), ("status", 1)])
        # Tournament indexes
        tournaments_col.create_index("active", **_idx_opts)
        tournaments_col.create_index("status", **_idx_opts)
        tournament_registrations_col.create_index(
            [("tournament_id", 1), ("user_id", 1)], unique=True, **_idx_opts
        )
        tournament_registrations_col.create_index("user_id", **_idx_opts)
        tournament_registrations_col.create_index("tournament_id", **_idx_opts)
        tournament_winners_col.create_index("tournament_id", **_idx_opts)
        # Tournament rounds indexes
        tournament_rounds_col.create_index(
            [("tournament_id", 1), ("round_no", 1)], unique=True, **_idx_opts
        )
        tournament_rounds_col.create_index("tournament_id", **_idx_opts)
        # Tournament results indexes
        tournament_results_col.create_index(
            [("tournament_id", 1), ("round_no", 1), ("team_id", 1)], unique=True, **_idx_opts
        )
        tournament_results_col.create_index("tournament_id", **_idx_opts)
        # Referral commissions indexes
        referral_commissions_col.create_index("event_id", unique=True, **_idx_opts)
        referral_commissions_col.create_index("sponsor_id", **_idx_opts)
        referral_commissions_col.create_index("earner_id", **_idx_opts)
        referral_commissions_col.create_index([("sponsor_id", 1), ("date", 1)], **_idx_opts)
        referral_commissions_col.create_index([("sponsor_id", 1), ("earner_id", 1), ("date", 1)], **_idx_opts)
        referral_commissions_col.create_index("timestamp", **_idx_opts)
        # Withdrawal sort indexes
        withdrawals_col.create_index([("user_id", 1), ("timestamp", -1)], **_idx_opts)
        # Rupee withdrawal sort indexes
        rupee_withdrawals_col.create_index([("user_id", 1), ("created_at", -1)], **_idx_opts)
        rupee_withdrawals_col.create_index("status", **_idx_opts)
        # Lottery indexes
        lottery_col.create_index("drawn", **_idx_opts)
        lottery_col.create_index("date", **_idx_opts)
        lottery_col.create_index([("drawn", 1), ("date", -1)], **_idx_opts)
        # Users username for admin search
        users_col.create_index("username", sparse=True, **_idx_opts)
        logger.info("MongoDB indexes ensured.")
    except Exception as idx_err:
        logger.warning("Index creation warning: %s", idx_err)

    logger.info("MongoDB connected successfully.")
except Exception as db_exc:
    logger.error("MongoDB connection failed: %s", db_exc)
    raise


# ============================================================
# 4. CONSTANTS
# ============================================================

TASK_CODES = {
    "yt1":   "CODE1",
    "yt2":   "CODE2",
    "yt3":   "CODE3",
    "web1":  "DASH98",
    "web2":  "GYM567",
    "web3":  "SHU234",
    "slot3": "SLOT3",
    "slot4": "SLOT4",
}

TASK_REWARDS = {
    "yt1":   10,
    "yt2":   10,
    "yt3":   10,
    "web1":  10,
    "web2":  10,
    "web3":  10,
    "slot3": 4,
    "slot4": 4,
}

ONE_TIME_TASK_IDS      = {"slot3", "slot4"}
WEB_TASK_IDS            = {"web1", "web2", "web3"}  # "Visit Site" cards — gated by web_tasks_active
MAX_YT_TASKS_PER_DAY  = 3
MAX_WEB_TASKS_PER_DAY = 3

CHANNEL_IDS                = ["official", "channel2", "channel3", "slot1", "slot2", "slot3", "slot4"]
CHANNEL_REWARD_PER_CHANNEL = 5          # default reward for official channels
CHANNEL_REWARDS            = {          # per-channel override (sponsor slots earn less)
    "slot1": 3,
    "slot2": 3,
}

AD_COOLDOWN_SECONDS = 10   # do ad claims ke beech ka gap (seconds)

# Official channels ka username SERVER par fix hai — client se aane wala URL in par trust nahi hota.
# Badalna ho to Render env: OFFICIAL_CHANNELS="official=@cdoternoffical,channel2=@chatdotern,channel3=@chatdotern"
OFFICIAL_CHANNEL_MAP = {"official": "@cdoternoffical", "channel2": "@chatdotern", "channel3": "@chatdotern"}
for _pair in (os.getenv("OFFICIAL_CHANNELS") or "").split(","):
    if "=" in _pair:
        _k, _v = _pair.split("=", 1)
        _k, _v = _k.strip().lower(), _v.strip()
        if _k in OFFICIAL_CHANNEL_MAP and _v:
            OFFICIAL_CHANNEL_MAP[_k] = _v if _v.startswith("@") else "@" + _v.lstrip("/").split("t.me/")[-1]

MAX_ADS_PER_DAY            = 10
AD_COIN_REWARD             = 5
AD_CLAIM_TOKEN_TTL_SECONDS = 300

PROMO_TASK_REWARD = 5
ALL_TASKS_BONUS   = 10

MIN_WITHDRAW      = 25000
MAX_WITHDRAW      = 100000
WITHDRAW_COOLDOWN = 86400

# ── Premium Membership ────────────────────────────────────────────────────
PREMIUM_TASK_BONUS_PCT    = 25    # Task reward pe +25% bonus
PREMIUM_SPIN_PER_DAY      = 15   # Premium: 15 spins/day (free: SPIN_PER_DAY)
PREMIUM_MIN_WITHDRAW      = 10000 # Premium: lower withdrawal minimum
PREMIUM_REFERRAL_NEEDED   = 2    # Premium: sirf 2 referrals chahiye
PREMIUM_AD_REWARD         = 10   # Premium: 10 coins/ad (normal: AD_COIN_REWARD=5)
PREMIUM_PLANS = {
    "weekly":    {"label": "Weekly",    "days": 7,   "price": 29},
    "monthly":   {"label": "Monthly",   "days": 30,  "price": 79},
    "quarterly": {"label": "Quarterly", "days": 90,  "price": 199},
}
# ─────────────────────────────────────────────────────────────────────────

# ============================================================
# 4a-2. REFERRAL COMMISSION SYSTEM
# ============================================================

# ============================================================
# 4a-1. TOURNAMENT SYSTEM
# ============================================================

MAX_TOURNAMENTS   = 5   # Ek saath kitne tournaments active reh sakte hain
TOURNAMENT_STATES = ["coming_soon", "registration_open", "registration_closed", "match_live", "completed"]
TOURNAMENT_STATE_LABELS = {
    "coming_soon":          "Coming Soon",
    "registration_open":    "Registration Open",
    "registration_closed":  "Registration Closed",
    "match_live":           "Match Live",
    "completed":            "Completed",
}

# Placement Points table (BGMI/FF standard)
PLACEMENT_POINTS = {1: 12, 2: 9, 3: 8, 4: 7, 5: 6, 6: 5, 7: 4, 8: 3, 9: 2, 10: 1, 11: 1, 12: 1}

def get_placement_points(rank: int) -> int:
    """Rank se placement points return karo."""
    return PLACEMENT_POINTS.get(int(rank), 0)


def format_team_id(counter: int) -> str:
    """Integer counter ko T001 format mein convert karo."""
    return f"T{counter:03d}"



COMMISSION_RATE          = 0.10   # 10% commission on eligible earnings
COMMISSION_DAILY_LIMIT   = 200    # Max commission coins a sponsor earns per day
COMMISSION_PER_REF_LIMIT = 50     # Max commission from a single referral per day
ACTIVE_REF_MIN_COINS     = 10     # Referral is "active" if they've earned >= this many coins

# Milestone rewards — claimed once per sponsor when active referral count is reached
MILESTONES = [
    {"id": "ms_5",  "count": 5,  "reward": 500,  "badge": None},
    {"id": "ms_10", "count": 10, "reward": 1000, "badge": None},
    {"id": "ms_25", "count": 25, "reward": 2500, "badge": None},
    {"id": "ms_50", "count": 50, "reward": 0,    "badge": "vip"},
]

DEVICE_RESET_COOLDOWN_DAYS = 3

# ============================================================
# 4b. SPIN WHEEL + COIN MINING DEFAULTS
# ============================================================

# --- Spin Wheel ---
SPIN_PER_DAY     = 5       # Max spins per day
SPIN_AD_REQUIRED = True    # Har spin ke liye 1 ad zaroori hai
SPIN_TOKEN_TTL   = 300     # Ad token validity: 5 min

# Rewards list aur unka weight (probability)
# 0 = Miss (koi coin nahi)
SPIN_REWARDS = [0,  5,  10, 15, 20,  30,  50,  100]
SPIN_WEIGHTS = [15, 30, 25, 15, 8,   4,   2,   1  ]

# --- Coin Mining ---
MINING_ADS_REQUIRED   = 2  # Mining shuru karne ke liye 2 ads dekhne honge
MINING_COOLDOWN_SECS  = 60  # 1 minute baad hi dubara mine kar sakte ho
MINING_DURATION_HOURS = 1  # 1 ghante ki mining session
MINING_REWARD         = 30 # 1 session = 30 coins
MINING_LEVEL_REWARDS  = {1: 30, 2: 50, 3: 75}   # coins per level
MINING_LEVEL_COSTS    = {2: 200, 3: 500}         # upgrade cost in coins
MINING_TOKEN_TTL      = 300

# --- 💣 Bomb Box Challenge ---
BOMB_BOX_COOLDOWN_SECS = 900           # 15 minutes between games
BOMB_BOX_REWARDS       = [5, 10, 20]   # Coins in the 3 safe boxes
BOMB_BOX_GAME_TTL      = 300           # 5 min to pick a box or game expires
BOMB_BOX_FUN_WIN_MSGS  = [
    "🎉 *Lucky! Reward mil gaya!*",
    "💰 *Coins wallet mein hain! Boom!*",
    "⚡ *Amazing! You survived the blast!*",
    "🔥 *Jackpot Win! Keep it up!*",
    "😎 *Nailed it! Sabse smart player!*",
]
BOMB_BOX_FUN_BOMB_MSGS = [
    "💣 *Boom! Better Luck Next Time!*",
    "😭 *Oops! Bomb blast ho gaya!*",
    "💥 *KABOOM! Try again in 15 min!*",
    "🙈 *Nooo! That was the bomb!*",
    "😤 *Itna close! Par boom ho gaya...*",
]

_feature_cfg_cache      = None
_feature_cfg_cache_time = 0.0
FEATURE_CFG_CACHE_TTL   = 30


def get_feature_config() -> dict:
    """
    DB se spin_active + mining_active + bomb_box_active fetch karo.
    Default: sab active.
    Admin /togglespin, /togglemining, /togglebomb se control kar sakta hai.
    Also returns tournament_lock_active + tournament_lock_features for the
    optional Tournament Lock Mode (admin/tournament_lock endpoint se set hota hai).
    """
    global _feature_cfg_cache, _feature_cfg_cache_time
    now = time.time()
    if _feature_cfg_cache is not None and now - _feature_cfg_cache_time < FEATURE_CFG_CACHE_TTL:
        return _feature_cfg_cache
    try:
        doc = config_col.find_one({"_id": "feature_config"}) or {}
        merged = {
            "spin_active":      bool(doc.get("spin_active",      True)),
            "mining_active":    bool(doc.get("mining_active",    True)),
            "bomb_box_active":  bool(doc.get("bomb_box_active",  True)),
            # BUG FIX #1: web_tasks_active aur premium_active pehle missing the
            # is wajah se frontend mein dono hamesha LOCKED dikhte the
            "web_tasks_active": bool(doc.get("web_tasks_active", True)),
            "premium_active":   bool(doc.get("premium_active",   True)),
            # Referral requirement toggle (/togglereferral). Default = env REFERRAL_ACTIVE.
            "referral_active":  bool(doc.get("referral_active",  REFERRAL_ACTIVE)),
            # ── Tournament Lock Mode ──────────────────────────────────────────
            "tournament_lock_active":   bool(doc.get("tournament_lock_active",   False)),
            "tournament_lock_features": list(doc.get("tournament_lock_features", [])),
        }
    except Exception:
        merged = {
            "spin_active": True, "mining_active": True, "bomb_box_active": True,
            "web_tasks_active": True, "premium_active": True,  # BUG FIX #1
            "referral_active": REFERRAL_ACTIVE,
            "tournament_lock_active": False, "tournament_lock_features": [],
        }
    _feature_cfg_cache      = merged
    _feature_cfg_cache_time = now
    return merged


def _bust_feature_cache() -> None:
    global _feature_cfg_cache, _feature_cfg_cache_time
    _feature_cfg_cache      = None
    _feature_cfg_cache_time = 0.0


# ============================================================
# 4c. LOTTERY DEFAULTS
# ============================================================

LOTTERY_DEFAULTS = {
    "ticket_price": 50,
    "prize":        500,
    "active":       True,
}
_lottery_cfg_cache      = None
_lottery_cfg_cache_time = 0.0
LOTTERY_CFG_CACHE_TTL   = 60

SUPPORT_MAX_MSGS                  = 1
SUPPORT_WINDOW_HRS                = 24
TASK_FAIL_COOLDOWN                = 60
TASK_MAX_FAILS                    = 3
VALID_TASK_IDS                    = set(TASK_CODES.keys())
GROUP_CODE_FILTER_ENABLED         = True
GROUP_CODE_MAX_VIOLATIONS         = 3
GROUP_CODE_VIOLATION_WINDOW_HOURS = 24
DEFAULT_GROUP_CODE_PATTERNS       = [
    r"\b[A-Z]{3}\b",
    r"\b\d{3}\b",
]


# ============================================================
# 5. IN-MEMORY RATE LIMIT CACHE
# ============================================================

_rate_cache: dict = {}
_rate_cache_lock  = threading.Lock()


def is_rate_limited(key: str, cooldown_seconds: int) -> bool:
    now = time.time()
    with _rate_cache_lock:
        expires = _rate_cache.get(key, 0.0)
        if expires > now:
            return True
        _rate_cache[key] = now + cooldown_seconds
        return False


# ── MongoDB-backed per-key lock (multi-worker safe) ───────────────────────
# Ek hi user ki do requests ek saath chalein to doosri ko turant mana kar do.
# rate_limits collection par expires_at TTL index pehle se hai (crash hone par
# lock apne aap expire ho jata hai); stale lock yahin hata dete hain.
def acquire_db_lock(key: str, ttl_seconds: int = 30) -> bool:
    lock_id = f"lock:{key}"
    now = datetime.utcnow()
    for _ in range(2):
        try:
            rate_col.insert_one({"_id": lock_id, "expires_at": now + timedelta(seconds=ttl_seconds)})
            return True
        except pymongo.errors.DuplicateKeyError:
            # Purana (expired) lock ho to hata ke ek baar aur try karo
            rate_col.delete_one({"_id": lock_id, "expires_at": {"$lt": now}})
        except Exception as exc:
            logger.error("acquire_db_lock error (%s): %s", key, exc)
            return True   # DB hiccup par user ko block mat karo — baaki guards active hain
    return False


def release_db_lock(key: str) -> None:
    try:
        rate_col.delete_one({"_id": f"lock:{key}"})
    except Exception as exc:
        logger.warning("release_db_lock error (%s): %s", key, exc)


def md_safe(text) -> str:
    """Legacy Telegram Markdown ke special chars escape karo (user-supplied naam/text ke liye)."""
    out = str(text if text is not None else "")
    for ch in ("\\", "_", "*", "`", "["):
        out = out.replace(ch, "\\" + ch)
    return out


def _cleanup_rate_cache() -> None:
    while True:
        time.sleep(300)
        now = time.time()
        with _rate_cache_lock:
            expired = [k for k, v in _rate_cache.items() if v <= now]
            for k in expired:
                del _rate_cache[k]
        if expired:
            logger.debug("Rate cache cleanup: removed %d expired keys.", len(expired))


# ============================================================
# 5b. USER DATA / PREMIUM / REFERRAL TTL CACHE
# — Reduces MongoDB reads when many users are online
# ============================================================

USER_CACHE_TTL    = 15   # seconds — /get_user served from cache
PREMIUM_CACHE_TTL = 60   # seconds — premium status cache
REFERRAL_CACHE_TTL= 30   # seconds — referral list cache

_user_cache:     dict = {}   # user_id -> (ts, response_dict)
_premium_cache:  dict = {}   # user_id -> (ts, premium_dict)
_referral_cache: dict = {}   # user_id -> (ts, referral_str)

_user_cache_lock     = threading.Lock()
_premium_cache_lock  = threading.Lock()
_referral_cache_lock = threading.Lock()


# ── Getters ──────────────────────────────────────────────────

def _get_user_cache(user_id: int):
    with _user_cache_lock:
        entry = _user_cache.get(user_id)
        if entry and time.time() - entry[0] < USER_CACHE_TTL:
            return entry[1]
    return None


def _set_user_cache(user_id: int, data: dict):
    with _user_cache_lock:
        _user_cache[user_id] = (time.time(), data)


def _get_premium_cache(user_id: int):
    with _premium_cache_lock:
        entry = _premium_cache.get(user_id)
        if entry and time.time() - entry[0] < PREMIUM_CACHE_TTL:
            return entry[1]
    return None


def _set_premium_cache(user_id: int, data: dict):
    with _premium_cache_lock:
        _premium_cache[user_id] = (time.time(), data)


def _get_referral_cache(user_id: int):
    with _referral_cache_lock:
        entry = _referral_cache.get(user_id)
        if entry and time.time() - entry[0] < REFERRAL_CACHE_TTL:
            return entry[1]
    return None


def _set_referral_cache(user_id: int, data: str):
    with _referral_cache_lock:
        _referral_cache[user_id] = (time.time(), data)


# ── Invalidation (call after any DB write for a user) ────────

def _invalidate_user_cache(user_id: int):
    """Remove cached data for a user so next request fetches fresh from DB."""
    with _user_cache_lock:
        _user_cache.pop(user_id, None)
    with _premium_cache_lock:
        _premium_cache.pop(user_id, None)
    with _referral_cache_lock:
        _referral_cache.pop(user_id, None)


def _clear_all_caches():
    """Flush every in-memory cache — use via /cache_clear admin command."""
    with _user_cache_lock:
        _user_cache.clear()
    with _premium_cache_lock:
        _premium_cache.clear()
    with _referral_cache_lock:
        _referral_cache.clear()
    _bust_feature_cache()
    logger.info("All in-memory caches cleared by admin.")


def _cache_stats() -> dict:
    """Return current cache sizes for /server_stats command."""
    now = time.time()
    with _user_cache_lock:
        u_total = len(_user_cache)
        u_live  = sum(1 for ts, _ in _user_cache.values() if now - ts < USER_CACHE_TTL)
    with _premium_cache_lock:
        p_live = sum(1 for ts, _ in _premium_cache.values() if now - ts < PREMIUM_CACHE_TTL)
    with _referral_cache_lock:
        r_live = sum(1 for ts, _ in _referral_cache.values() if now - ts < REFERRAL_CACHE_TTL)
    with _rate_cache_lock:
        rate_keys = len(_rate_cache)
    return {
        "user_cache_total": u_total,
        "user_cache_live":  u_live,
        "premium_live":     p_live,
        "referral_live":    r_live,
        "rate_keys":        rate_keys,
    }


# ============================================================
# 5a-2. TASK IDEMPOTENCY LOCK
# ── Ek hi task submit request ek waqt mein process ho —
# ── double-tap / network retry se duplicate reward nahi milega
# ============================================================

_task_idem_locks: dict[str, float] = {}   # key → acquired_at timestamp
_task_idem_lock  = threading.Lock()
_TASK_IDEM_TTL   = 6.0  # seconds — itne time ke baad auto-expire

def _acquire_task_lock(key: str) -> bool:
    """True = lock mila (proceed karo), False = already processing (reject karo)."""
    now = time.time()
    with _task_idem_lock:
        expired = [k for k, ts in _task_idem_locks.items() if now - ts > _TASK_IDEM_TTL]
        for k in expired:
            del _task_idem_locks[k]
        if key in _task_idem_locks:
            return False
        _task_idem_locks[key] = now
        return True

def _release_task_lock(key: str) -> None:
    with _task_idem_lock:
        _task_idem_locks.pop(key, None)


# ============================================================
# 5a-3. SUSPICIOUS ACTIVITY FLAG
# ── Baar baar already-completed task claim karne ki koshish
# ── silently MongoDB mein flag — admin ko dikhta hai, user ko nahi
# ============================================================

_SUSPICIOUS_ALREADY_DONE_THRESHOLD = 5  # itni baar try karne par flag
_susp_attempt_cache: dict[str, int] = {}  # f"{user_id}_{task_id}" → count
_susp_attempt_lock  = threading.Lock()

def _record_suspicious_attempt(user_id: int, reason: str) -> None:
    """User ko MongoDB mein silently flag karo — background thread mein."""
    def _do_flag():
        try:
            users_col.update_one(
                {"user_id": user_id},
                {"$set":  {"suspicious_activity": True},
                 "$push": {"suspicious_reasons": {
                     "reason": reason,
                     "at":     datetime.utcnow(),
                 }}},
            )
            logger.warning("Suspicious activity flagged: user=%s reason=%s", user_id, reason)
        except Exception as exc:
            logger.error("_record_suspicious_attempt error: %s", exc)
    Thread(target=_do_flag, daemon=True).start()

def _check_and_flag_already_done(user_id: int, task_id: str) -> None:
    """Already-complete task par baar baar try karne par flag karo."""
    key = f"{user_id}_{task_id}"
    with _susp_attempt_lock:
        _susp_attempt_cache[key] = _susp_attempt_cache.get(key, 0) + 1
        count = _susp_attempt_cache[key]
    if count >= _SUSPICIOUS_ALREADY_DONE_THRESHOLD:
        _record_suspicious_attempt(user_id, f"repeated_task_claim:{task_id}:{count}x")
        with _susp_attempt_lock:
            _susp_attempt_cache[key] = 0  # counter reset


# ============================================================
# 5b. SECURITY — IP RATE LIMIT + SUSPICIOUS ACTIVITY + ADMIN LOCKOUT
# ============================================================

# --- Constants ---
IP_RATE_LIMIT_REQUESTS  = 100   # Max requests per IP per minute (bina Telegram login wale / anjaan clients)
USER_RATE_LIMIT_REQUESTS = 120  # Max requests per Telegram user per minute (verified initData wale)
IP_RATE_LIMIT_WINDOW    = 60    # Window in seconds
IP_BAN_DURATION         = 120   # 2 min ban after exceeding limit (IP ya user)

ADMIN_MAX_FAIL_ATTEMPTS = 5     # Wrong admin tokens allowed
ADMIN_LOCKOUT_SECONDS   = 900   # 15 min lockout after 5 fails

SUSPICIOUS_THRESHOLD    = 80    # Requests per minute to trigger alert

# --- In-memory trackers ---
_ip_request_log:      dict = {}   # { ip: [(timestamp, endpoint), ...] }
_ip_banned:           dict = {}   # { ip: ban_expires_timestamp }
_failed_admin_logins: dict = {}   # { ip: {"count": int, "expires": float} }
_suspicious_alerted:  dict = {}   # { ip: last_alert_timestamp }
_security_lock = threading.Lock()


def _is_private_ip(ip: str) -> bool:
    try:
        return ipaddress.ip_address(ip).is_private
    except ValueError:
        return False


def _get_client_ip() -> str:
    """Request context se real IP nikalo.

    HISTORY: originally took the LAST entry in X-Forwarded-For (this worked
    correctly for a long time on Render). One incident showed a private
    10.x.x.x address as the last entry (likely an internal health-check hop),
    which triggered a false "suspicious activity" ban — so a previous fix
    switched to taking the FIRST public entry instead, on the assumption that
    Render appends internal hops at the end.

    BUG FIX: that assumption was wrong for this deployment — switching to
    "first" caused MANY distinct real users to get bucketed under the same
    detected IP (apparently Render's edge/entry hop, shared across users, was
    ending up first), so their combined traffic tripped the rate-limit and
    got everyone blocked together within minutes — exactly what was reported
    (tournament/coins/spin all stuck loading shortly after each deploy).

    Reverted to trusting the LAST entry (the original, working assumption for
    this specific Render setup) — but still skips any private/internal
    address if one shows up in that position, so the original edge-case bug
    stays fixed without breaking the common case.
    """
    forwarded = request.headers.get("X-Forwarded-For", "")
    if forwarded:
        ips = [ip.strip() for ip in forwarded.split(",") if ip.strip()]
        public_ips = [ip for ip in ips if not _is_private_ip(ip)]
        if public_ips:
            return public_ips[-1]
        if ips:
            return ips[-1]
    return request.remote_addr or ""


def _is_ip_banned(ip: str) -> bool:
    """Check karo agar IP temporarily banned hai."""
    now = time.time()
    with _security_lock:
        expires = _ip_banned.get(ip, 0.0)
        return expires > now


def _ban_ip(ip: str, duration: int = IP_BAN_DURATION) -> None:
    """IP ko temporarily ban karo."""
    with _security_lock:
        _ip_banned[ip] = time.time() + duration
    logger.warning("SECURITY: IP %s banned for %ds due to rate limit breach.", ip, duration)


def _record_ip_request(ip: str, endpoint: str) -> int:
    """
    IP ka request count track karo last 60 seconds mein.
    Returns: current count in window.
    """
    now = time.time()
    cutoff = now - IP_RATE_LIMIT_WINDOW
    with _security_lock:
        history = _ip_request_log.get(ip, [])
        history = [(ts, ep) for ts, ep in history if ts > cutoff]
        history.append((now, endpoint))
        _ip_request_log[ip] = history
        return len(history)


def _alert_admin_suspicious(ip: str, count: int, endpoint: str) -> None:
    """Admin ko Telegram pe suspicious activity alert bhejo (max 1 alert per 5 min per IP)."""
    now = time.time()
    with _security_lock:
        last = _suspicious_alerted.get(ip, 0.0)
        if now - last < 300:
            return
        _suspicious_alerted[ip] = now

    def _send():
        try:
            bot.send_message(
                ADMIN_ID,
                f"\u26a0\ufe0f *Suspicious Activity Detected!*\n\n"
                f"\U0001f310 IP: `{ip}`\n"
                f"\U0001f4ca Requests: `{count}` in last 60 seconds\n"
                f"\U0001f517 Endpoint: `{endpoint}`\n\n"
                f"_IP has been temporarily blocked for {IP_BAN_DURATION // 60} minutes._",
                parse_mode="Markdown",
            )
        except Exception as exc:
            logger.warning("Suspicious alert send failed: %s", exc)

    threading.Thread(target=_send, daemon=True, name=f"sec-alert-{ip}").start()


def check_ip_security(endpoint: str) -> tuple[bool, str]:
    """
    Har request ke liye call karo.
    Returns: (allowed: bool, reason: str)
    """
    ip = _get_client_ip()
    if not ip:
        return True, ""

    # Telegram login (initData) verify ho jaye to limit USER ke hisaab se lagti hai, IP ke hisaab se nahi.
    # Kyunki mobile data / college Wi-Fi par hazaron log ek hi IP share karte hain — ek ke spam se baaki block na hon.
    key, limit = ip, IP_RATE_LIMIT_REQUESTS
    _init = request.headers.get("X-Telegram-Init-Data", "")
    if _init:
        _params = verify_telegram_init_data(_init, max_age=TG_AUTH_MAX_AGE)
        if _params:
            try:
                _uid = int(json.loads(_params.get("user", "{}")).get("id", 0))
            except Exception:
                _uid = 0
            if _uid:
                key, limit = f"u:{_uid}", USER_RATE_LIMIT_REQUESTS

    if _is_ip_banned(key):
        logger.warning("SECURITY: Blocked request from banned %s to %s", key, endpoint)
        return False, "Too many requests. Please wait 2 minutes and try again."

    count = _record_ip_request(key, endpoint)

    if count > limit:
        _ban_ip(key)
        _alert_admin_suspicious(f"{key} (ip {ip})" if key != ip else ip, count, endpoint)
        return False, "Too many requests. Please wait 2 minutes and try again."

    if count > SUSPICIOUS_THRESHOLD:
        _alert_admin_suspicious(f"{key} (ip {ip})" if key != ip else ip, count, endpoint)

    return True, ""


def check_admin_login_attempt(ip: str, success: bool) -> tuple[bool, int]:
    """
    Admin login attempts track karo.
    Returns: (allowed: bool, remaining_attempts: int)
    """
    now = time.time()
    with _security_lock:
        entry = _failed_admin_logins.get(ip, {"count": 0, "expires": 0.0})

        if entry["expires"] > now:
            remaining_secs = int(entry["expires"] - now)
            return False, remaining_secs

        if success:
            _failed_admin_logins.pop(ip, None)
            return True, 0

        count = entry["count"] + 1
        if count >= ADMIN_MAX_FAIL_ATTEMPTS:
            _failed_admin_logins[ip] = {"count": count, "expires": now + ADMIN_LOCKOUT_SECONDS}
            logger.warning("SECURITY: Admin login locked for IP %s after %d failed attempts.", ip, count)
        else:
            _failed_admin_logins[ip] = {"count": count, "expires": 0.0}

        return True, ADMIN_MAX_FAIL_ATTEMPTS - count


def _is_admin_locked(ip: str) -> tuple[bool, int]:
    """Sirf check karo agar IP locked hai — counter increment mat karo."""
    now = time.time()
    with _security_lock:
        entry = _failed_admin_logins.get(ip, {"count": 0, "expires": 0.0})
        if entry["expires"] > now:
            return True, int(entry["expires"] - now)
        return False, 0


def _cleanup_security_caches() -> None:
    """Purane IP ban/tracking data clean karo — memory leak se bachao."""
    while True:
        time.sleep(600)
        now = time.time()
        cutoff = now - IP_RATE_LIMIT_WINDOW
        with _security_lock:
            for ip in list(_ip_request_log.keys()):
                _ip_request_log[ip] = [(ts, ep) for ts, ep in _ip_request_log[ip] if ts > cutoff]
                if not _ip_request_log[ip]:
                    del _ip_request_log[ip]
            for ip in list(_ip_banned.keys()):
                if _ip_banned[ip] <= now:
                    del _ip_banned[ip]
            for ip in list(_failed_admin_logins.keys()):
                if _failed_admin_logins[ip]["expires"] <= now:
                    del _failed_admin_logins[ip]
            for ip in list(_suspicious_alerted.keys()):
                if _suspicious_alerted[ip] < now - 600:
                    del _suspicious_alerted[ip]
        logger.debug("Security cache cleanup done.")


# ============================================================
# 6. LEADERBOARD CACHE
# ============================================================

_leaderboard_cache      = "none"
_leaderboard_cache_time = 0.0
LEADERBOARD_TTL         = 600


def get_leaderboard_cached() -> str:
    global _leaderboard_cache, _leaderboard_cache_time
    now = time.time()
    if now - _leaderboard_cache_time < LEADERBOARD_TTL:
        return _leaderboard_cache
    _leaderboard_cache      = get_leaderboard()
    _leaderboard_cache_time = now
    return _leaderboard_cache


def refresh_leaderboard_loop() -> None:
    global _leaderboard_cache, _leaderboard_cache_time
    while True:
        time.sleep(LEADERBOARD_TTL)
        try:
            _leaderboard_cache      = get_leaderboard()
            _leaderboard_cache_time = time.time()
            logger.info("Leaderboard cache refreshed.")
        except Exception as exc:
            logger.error("Leaderboard refresh error: %s", exc)


# ============================================================
# 6b. TASK CODES CACHE
# ============================================================

_task_codes_cache      = None
_task_codes_cache_time = 0.0
TASK_CODES_CACHE_TTL   = 300


def get_live_task_codes() -> dict:
    global _task_codes_cache, _task_codes_cache_time
    now = time.time()
    if _task_codes_cache is not None and now - _task_codes_cache_time < TASK_CODES_CACHE_TTL:
        return _task_codes_cache
    try:
        cfg = config_col.find_one({"_id": "task_codes"})
        if cfg and cfg.get("codes"):
            _task_codes_cache      = cfg["codes"]
            _task_codes_cache_time = now
            return _task_codes_cache
    except Exception:
        pass
    _task_codes_cache      = TASK_CODES
    _task_codes_cache_time = now
    return TASK_CODES


# ============================================================
# 7. ADMIN TOKEN HELPER
# ============================================================

def check_admin_token(req) -> bool:
    provided = req.headers.get("X-Admin-Token", "").strip()
    if not ADMIN_TOKEN or not provided:
        return False
    # Timing-safe comparison — prevents timing-attack token enumeration
    return hmac.compare_digest(provided, ADMIN_TOKEN)


# ============================================================
# 8. TELEGRAM INIT DATA VERIFICATION
# ============================================================

def verify_telegram_init_data(init_data: str, max_age: int = 86400) -> dict | None:
    if not init_data:
        return None
    try:
        params        = dict(parse_qsl(init_data, strict_parsing=True))
        received_hash = params.pop("hash", None)
        if not received_hash:
            return None
        data_check_string = "\n".join(
            f"{k}={v}" for k, v in sorted(params.items())
        )
        secret_key = hmac.new(
            b"WebAppData", BOT_TOKEN.encode(), hashlib.sha256
        ).digest()
        computed = hmac.new(
            secret_key, data_check_string.encode(), hashlib.sha256
        ).hexdigest()
        if not hmac.compare_digest(computed, received_hash):
            return None
        auth_date = int(params.get("auth_date", 0))
        if time.time() - auth_date > max_age:
            return None
        return params
    except Exception as exc:
        logger.warning("initData verification failed: %s", exc)
        return None


# ============================================================
# 9. RATE LIMITING (MongoDB-backed)
# ============================================================

def check_support_limit(user_id: int) -> tuple[bool, str]:
    now  = datetime.utcnow()
    user = users_col.find_one(
        {"user_id": user_id},
        {"support_window_start": 1, "support_count": 1},
    )
    if not user:
        return False, "User not found."

    window_start_str = user.get("support_window_start", "")
    count            = user.get("support_count", 0)
    window_expired   = True

    if window_start_str:
        try:
            start_dt = datetime.fromisoformat(window_start_str)
            if now - start_dt < timedelta(hours=SUPPORT_WINDOW_HRS):
                window_expired = False
        except ValueError:
            pass

    if window_expired:
        users_col.update_one(
            {"user_id": user_id},
            {"$set": {"support_window_start": now.isoformat(), "support_count": 0}},
        )
        return True, ""

    if count >= SUPPORT_MAX_MSGS:
        start_dt  = datetime.fromisoformat(window_start_str)
        remaining = timedelta(hours=SUPPORT_WINDOW_HRS) - (now - start_dt)
        h = int(remaining.total_seconds() // 3600)
        m = int((remaining.total_seconds() % 3600) // 60)
        return False, f"Daily message limit reached. Try again in {h}h {m}m."

    return True, ""


# ============================================================
# 10. TASK ATTEMPT TRACKING
# ============================================================

def is_task_attempt_blocked(user_id: int, task_id: str) -> bool:
    block_key = f"task_block_{user_id}_{task_id}"
    now       = datetime.utcnow()
    try:
        doc = rate_col.find_one({"_id": block_key})
        if doc and doc.get("expires_at") > now:
            return True
        return False
    except Exception as exc:
        logger.error("Task block check error: %s", exc)
        return False


def record_task_fail(user_id: int, task_id: str) -> None:
    counter_key = f"task_fail_{user_id}_{task_id}"
    block_key   = f"task_block_{user_id}_{task_id}"
    now         = datetime.utcnow()
    try:
        doc           = rate_col.find_one({"_id": counter_key})
        current_count = doc.get("count", 0) if doc else 0
        new_count     = current_count + 1
        rate_col.update_one(
            {"_id": counter_key},
            {"$set": {"count": new_count, "expires_at": now + timedelta(seconds=TASK_FAIL_COOLDOWN)}},
            upsert=True,
        )
        if new_count >= TASK_MAX_FAILS:
            rate_col.update_one(
                {"_id": block_key},
                {"$set": {"expires_at": now + timedelta(seconds=TASK_FAIL_COOLDOWN)}},
                upsert=True,
            )
            rate_col.delete_one({"_id": counter_key})
    except Exception as exc:
        logger.error("Record task fail error: %s", exc)


def clear_task_fail_counter(user_id: int, task_id: str) -> None:
    counter_key = f"task_fail_{user_id}_{task_id}"
    try:
        rate_col.delete_one({"_id": counter_key})
    except Exception as exc:
        logger.error("Clear task fail error: %s", exc)


# ============================================================
# 11. CHANNEL MEMBERSHIP VERIFICATION
# ============================================================

def extract_channel_username(url: str) -> str | None:
    if not url:
        return None
    match = re.search(r"t\.me/([a-zA-Z0-9_]+)", url)
    if match:
        username = match.group(1)
        if username.lower() in ("joinchat", "share", "+"):
            return None
        return "@" + username
    return None


def verify_channel_membership(
    channel_id_or_username: str,
    user_id: int,
    max_retries: int = 3,
    retry_delay: float = 2.0,
) -> bool:
    for attempt in range(1, max_retries + 1):
        try:
            member = bot.get_chat_member(channel_id_or_username, user_id)
            if member.status in ("member", "administrator", "creator"):
                return True
            logger.debug(
                "Membership check attempt %d/%d: user %s status='%s' in %s",
                attempt, max_retries, user_id, member.status, channel_id_or_username,
            )
        except Exception as exc:
            logger.warning(
                "Membership check attempt %d/%d failed for %s (user %s): %s",
                attempt, max_retries, channel_id_or_username, user_id, exc,
            )
        if attempt < max_retries:
            time.sleep(retry_delay)
    logger.info(
        "Membership check: user %s NOT confirmed in %s after %d attempts.",
        user_id, channel_id_or_username, max_retries,
    )
    return False


# ============================================================
# 12. INPUT SANITIZATION & GROUP HELPERS
# ============================================================

def sanitize_text(value: str, max_length: int = 1000) -> str:
    if not isinstance(value, str):
        return ""
    return value.strip()[:max_length]


# ── Premium Membership Helpers ────────────────────────────────────────────
def is_premium(user_id: int) -> bool:
    """Returns True if user has active (non-expired) premium membership."""
    try:
        u = users_col.find_one({"user_id": user_id}, {"premium": 1, "premium_expiry": 1})
        if not u or not u.get("premium"):
            return False
        expiry = u.get("premium_expiry")
        if expiry and datetime.utcnow() > expiry:
            users_col.update_one({"user_id": user_id}, {"$set": {"premium": False}})
            return False
        return True
    except Exception:
        return False


def get_premium_info(user_id: int) -> dict:
    """Returns premium status dict for a user — served from cache when possible."""
    cached = _get_premium_cache(user_id)
    if cached is not None:
        return cached
    try:
        u = users_col.find_one(
            {"user_id": user_id},
            {"premium": 1, "premium_expiry": 1, "premium_plan": 1},
        )
        if not u or not u.get("premium"):
            result = {"premium": False}
            _set_premium_cache(user_id, result)
            return result
        expiry = u.get("premium_expiry")
        if expiry and datetime.utcnow() > expiry:
            users_col.update_one({"user_id": user_id}, {"$set": {"premium": False}})
            result = {"premium": False}
            _set_premium_cache(user_id, result)
            return result
        days_left = max(0, (expiry - datetime.utcnow()).days) if expiry else 9999
        result = {
            "premium":   True,
            "expiry":    expiry.strftime("%d %b %Y") if expiry else "Lifetime",
            "days_left": days_left,
            "plan":      u.get("premium_plan", "Standard"),
        }
        _set_premium_cache(user_id, result)
        return result
    except Exception:
        return {"premium": False}
# ─────────────────────────────────────────────────────────────────────────


def is_group_chat(message) -> bool:
    return getattr(message.chat, "type", "") in ("group", "supergroup")


def get_bot_user_id() -> int | None:
    if not hasattr(get_bot_user_id, "_bot_id"):
        try:
            get_bot_user_id._bot_id = bot.get_me().id
        except Exception as exc:
            logger.warning("Unable to fetch bot user ID: %s", exc)
            get_bot_user_id._bot_id = None
    return get_bot_user_id._bot_id


def bot_has_group_moderation_rights(chat_id: int) -> tuple[bool, bool]:
    bot_id = get_bot_user_id()
    if not bot_id:
        return False, False
    try:
        member = bot.get_chat_member(chat_id, bot_id)
        if member.status == "creator":
            return True, True
        if member.status != "administrator":
            return False, False
        can_delete = bool(getattr(member, "can_delete_messages", False))
        can_ban    = bool(getattr(member, "can_restrict_members", False))
        return can_delete, can_ban
    except Exception as exc:
        logger.warning("Unable to check bot moderation rights in chat %s: %s", chat_id, exc)
        return False, False


def get_group_code_patterns() -> list[str]:
    patterns = list(DEFAULT_GROUP_CODE_PATTERNS)
    try:
        custom_rules = code_filter_rules_col.find({"active": True}, {"pattern": 1, "_id": 0})
        patterns.extend(rule["pattern"] for rule in custom_rules if rule.get("pattern"))
    except Exception as exc:
        logger.warning("Unable to load custom group code patterns: %s", exc)
    return patterns


def message_matches_group_code_filter(text: str) -> str | None:
    if not text:
        return None
    for pattern in get_group_code_patterns():
        try:
            if re.search(pattern, text):
                return pattern
        except re.error as exc:
            logger.warning("Invalid group code filter pattern '%s': %s", pattern, exc)
    return None


def record_group_code_violation(chat_id: int, user_id: int) -> int:
    now          = datetime.utcnow()
    window_start = now - timedelta(hours=GROUP_CODE_VIOLATION_WINDOW_HOURS)
    try:
        current = group_code_violations_col.find_one({"chat_id": chat_id, "user_id": user_id})
        if current:
            last_violation_raw = current.get("last_violation_at", "")
            try:
                last_violation_at = datetime.fromisoformat(last_violation_raw)
            except Exception:
                last_violation_at = now
            count = 1 if last_violation_at < window_start else int(current.get("count", 0)) + 1
        else:
            count = 1
        group_code_violations_col.update_one(
            {"chat_id": chat_id, "user_id": user_id},
            {"$set": {"count": count, "last_violation_at": now.isoformat()}},
            upsert=True,
        )
        return count
    except Exception as exc:
        logger.error(
            "Unable to record group code violation for %s in %s: %s", user_id, chat_id, exc
        )
        return 1


# ============================================================
# 13. FLASK + BOT SETUP
# ============================================================

bot = telebot.TeleBot(BOT_TOKEN)
app = Flask(__name__)
# BUG FIX #2: Telegram Web (web.telegram.org) pehle block hota tha
CORS(app, origins=[
    FRONTEND_URL,
    "https://web.telegram.org",
    "https://webk.telegram.org",
    "https://webz.telegram.org",
    "null",   # kuch mobile webviews null origin bhejte hain
], supports_credentials=False)


# ============================================================
# 14. SECURITY HEADERS + IP FIREWALL
# ============================================================

@app.before_request
def ip_firewall():
    """Har request se pehle IP check karo — banned IPs block, suspicious IPs alert."""
    # Static assets ya health endpoint skip karo
    if request.path in ("/", "/favicon.ico"):
        return None

    ip = _get_client_ip()
    if not ip:
        return None

    # DIAGNOSTIC: sampled logging of the raw X-Forwarded-For chain vs what we
    # resolved it to, so a future IP-detection issue can be root-caused from
    # real evidence instead of guesswork (which is exactly how the last two
    # "fixes" here went wrong). ~1-in-200 requests, cheap enough to leave on.
    if random.randint(1, 200) == 1:
        logger.info("IP-DEBUG raw_xff=%r resolved=%r path=%s",
                    request.headers.get("X-Forwarded-For", ""), ip, request.path)

    allowed, reason = check_ip_security(request.path)
    if not allowed:
        logger.warning("FIREWALL: Blocked IP %s → %s", ip, request.path)
        return jsonify({"status": "error", "message": reason}), 429

    return None


# ------------------------------------------------------------
# TELEGRAM AUTH GUARD — user-specific routes par "kaun hai" verify karo
# ------------------------------------------------------------
# Pehle har route sirf URL/body ke user_id par bharosa karta tha. Telegram IDs
# public hote hain, isliye koi bhi dusre ka ID bhej kar uske coins nikal sakta tha.
# Ab frontend har request mein Telegram ka signed initData
# (header: X-Telegram-Init-Data) bhejta hai; yahan HMAC se verify hota hai aur
# URL/body ka user_id uske saath match hona zaroori hai.
#
# TG_AUTH_MODE (Render env var):  enforce (default) | log (sirf warning log) | off
# TG_AUTH_MAX_AGE (seconds):      initData kitna purana chalega (default 3 din)
TG_AUTH_MODE    = (os.getenv("TG_AUTH_MODE") or "enforce").strip().lower()
try:
    TG_AUTH_MAX_AGE = int(os.getenv("TG_AUTH_MAX_AGE") or 259200)
except ValueError:
    TG_AUTH_MAX_AGE = 259200
_TG_AUTH_EXEMPT_PREFIXES = ("/admin", "/mod")   # inke apne token checks hain


def _claimed_user_id():
    """Request jis user_id ke naam par aayi hai (URL / ?user_id= / JSON body). None = koi nahi."""
    raw = (request.view_args or {}).get("user_id")
    if raw is None:
        raw = request.args.get("user_id")
    if raw is None and request.method in ("POST", "PUT", "PATCH", "DELETE"):
        body = request.get_json(silent=True)
        if isinstance(body, dict):
            raw = body.get("user_id")
    if raw is None or raw == "":
        return None
    try:
        return int(raw)
    except (TypeError, ValueError):
        return -1   # malformed id — verified id se kabhi match nahi karega


def _verified_user_id_from_header():
    init_data = request.headers.get("X-Telegram-Init-Data", "")
    if not init_data:
        return None
    params = verify_telegram_init_data(init_data, TG_AUTH_MAX_AGE)
    if not params:
        return None
    try:
        return int(json.loads(params.get("user", "{}")).get("id", 0)) or None
    except Exception:
        return None


@app.before_request
def telegram_auth_guard():
    if TG_AUTH_MODE == "off" or request.method == "OPTIONS":
        return None
    path = request.path
    if path in ("/", "/favicon.ico") or path.startswith(_TG_AUTH_EXEMPT_PREFIXES):
        return None
    claimed = _claimed_user_id()
    if claimed is None:
        return None          # public route (leaderboard, config, tournament list, ...)
    verified = _verified_user_id_from_header()
    if verified is not None and verified == claimed:
        return None
    logger.warning("AUTH: %s %s claimed=%s verified=%s mode=%s",
                   request.method, path, claimed, verified, TG_AUTH_MODE)
    if TG_AUTH_MODE == "log":
        return None
    return jsonify({
        "status":  "error",
        "message": "Session verification failed. Please close and reopen the app from the bot.",
    }), 401


# ============================================================
# AD PROOF — coin claims se pehle server-side "ad dekha" ka saboot
# ============================================================
# Client requireAdWatch() se pehle /ad_gate_token/<uid> se ek single-use ticket leta hai, phir ad dikhata hai,
# aur claim request ke saath X-Ad-Token bhejta hai. Server ticket tabhi maanta hai jab: user wahi ho, ticket
# expire na hua ho, kam se kam AD_GATE_MIN_SECONDS beet chuke hon (ad ke bina turant claim nahi), aur ek hi baar use ho.
# Band karne ke liye Render env me AD_PROOF_ENFORCE=0 (jaise Monetag down ho aur claims chalane hon).
AD_PROOF_ENFORCE    = (os.getenv("AD_PROOF_ENFORCE") or "1").strip() not in ("0", "false", "off", "no")
AD_GATE_MIN_SECONDS = 5
AD_GATE_TTL_SECONDS = 600
_AD_GATED_PREFIXES  = ("/claim_daily/", "/do_spin/", "/claim_vip_task", "/bomb_box_start/",
                       "/verify_task", "/claim_channel", "/claim_allcomplete_bonus/")


@app.route("/ad_gate_token/<int:user_id>", methods=["POST"])
def ad_gate_token_api(user_id: int):
    if user_id <= 0:
        return jsonify({"status": "error", "message": "Invalid user ID."}), 400
    if is_rate_limited(f"adgate_{user_id}", 3):
        return jsonify({"status": "error", "message": "Please wait a moment."}), 429
    try:
        u = users_col.find_one({"user_id": user_id}, {"blocked": 1})
        if not u:
            return jsonify({"status": "error", "message": "User not found."}), 404
        if u.get("blocked"):
            return jsonify({"status": "error", "message": "Your account has been blocked."}), 403
        ad_reward_tokens_col.delete_many({"user_id": user_id, "source": "gate_ad"})   # ek waqt me ek hi ticket
        raw = secrets.token_urlsafe(32)
        now = datetime.utcnow()
        ad_reward_tokens_col.insert_one({
            "_id": hashlib.sha256(raw.encode()).hexdigest(), "user_id": user_id, "source": "gate_ad",
            "created_at": now, "expires_at": now + timedelta(seconds=AD_GATE_TTL_SECONDS),
        })
        return jsonify({"status": "success", "token": raw})
    except Exception as exc:
        logger.error("ad_gate_token error for %s: %s", user_id, exc)
        return jsonify({"status": "error", "message": "Server error."}), 500


@app.before_request
def ad_proof_guard():
    if not AD_PROOF_ENFORCE or request.method != "POST":
        return None
    path = request.path
    if not path.startswith(_AD_GATED_PREFIXES):
        return None
    uid = _claimed_user_id()
    if not uid or uid <= 0:
        return None          # user_id hi nahi — endpoint khud reject karega
    raw = (request.headers.get("X-Ad-Token") or "").strip()
    ok = False
    if raw:
        now = datetime.utcnow()
        try:
            ok = ad_reward_tokens_col.find_one_and_delete({
                "_id": hashlib.sha256(raw.encode()).hexdigest(),
                "user_id": uid, "source": "gate_ad",
                "expires_at": {"$gt": now},
                "created_at": {"$lte": now - timedelta(seconds=AD_GATE_MIN_SECONDS)},
            }) is not None
        except Exception as exc:
            logger.error("ad_proof_guard DB error: %s", exc)
            return None      # DB error par legit users ko mat roko
    if ok:
        return None
    logger.warning("AD-PROOF: blocked %s user=%s token=%s", path, uid, "yes" if raw else "none")
    return jsonify({"status": "error", "message": "Ad not completed. Please watch the full ad to claim."}), 403


@app.after_request
def add_security_headers(response):
    response.headers["X-Frame-Options"]        = "DENY"
    response.headers["X-Content-Type-Options"] = "nosniff"
    response.headers["X-XSS-Protection"]       = "1; mode=block"
    response.headers["Referrer-Policy"]        = "no-referrer"
    return response


# ============================================================
# 15. HELPER FUNCTIONS
# ============================================================

def get_leaderboard() -> str:
    try:
        top_users = list(
            users_col.find({}, {"user_id": 1, "coins": 1, "_id": 0})
            .sort("coins", -1)
            .limit(10)
        )
        # PRIVACY: frontend renders only "Player #N" (or "You") for the
        # leaderboard now — no username, no raw ID shown to anyone. user_id
        # still travels in this payload (needed for the "is this me"
        # highlight), but username is deliberately left out: it's directly
        # searchable/messageable on Telegram, so sending it here — even if
        # the UI never renders it — would still leak it to anyone checking
        # the raw API response in DevTools.
        data = [f"{u['user_id']}:{u.get('coins', 0)}" for u in top_users]
        return "|".join(data) if data else "none"
    except Exception as exc:
        logger.error("get_leaderboard error: %s", exc)
        return "none"


def get_referral_list(user_id: int) -> str:
    cached = _get_referral_cache(user_id)
    if cached is not None:
        return cached
    try:
        refs = list(
            users_col.find({"referred_by": str(user_id)}, {"user_id": 1, "_id": 0})
        )
        result = ",".join(str(r["user_id"]) for r in refs) if refs else ""
        _set_referral_cache(user_id, result)
        return result
    except Exception as exc:
        logger.error("get_referral_list error for %s: %s", user_id, exc)
        return ""


def get_referral_link(user_id: int) -> str:
    bot_username = BOT_USERNAME.lstrip("@")
    return f"https://t.me/{bot_username}?start={user_id}"


# ============================================================
# REFERRAL COMMISSION ENGINE
# ============================================================

def award_referral_commission(earner_id: int, coins_earned: int, source: str, event_id: str) -> None:
    """
    Earner ke sponsor ko 10% commission automatically credit karo.
    source: "task" | "game" | "ad"
    event_id: unique string to prevent duplicate commissions per earning event.
    Called in a daemon thread so it never blocks the main response.
    """
    if coins_earned <= 0:
        return
    try:
        earner = users_col.find_one(
            {"user_id": earner_id},
            {"referred_by": 1, "username": 1, "_id": 0},
        )
        if not earner or not earner.get("referred_by"):
            return

        try:
            sponsor_id = int(earner["referred_by"])
        except (ValueError, TypeError):
            return

        if sponsor_id == earner_id:
            return

        today      = str(date.today())
        commission = max(1, int(coins_earned * COMMISSION_RATE))

        # Idempotency: skip if event already processed
        if referral_commissions_col.find_one({"event_id": event_id}, {"_id": 1}):
            return

        # Sponsor daily cap
        daily_agg   = list(referral_commissions_col.aggregate([
            {"$match": {"sponsor_id": sponsor_id, "date": today}},
            {"$group": {"_id": None, "total": {"$sum": "$commission"}}},
        ]))
        total_today = daily_agg[0]["total"] if daily_agg else 0
        if total_today >= COMMISSION_DAILY_LIMIT:
            return

        # Per-referral daily cap
        per_ref_agg = list(referral_commissions_col.aggregate([
            {"$match": {"sponsor_id": sponsor_id, "earner_id": earner_id, "date": today}},
            {"$group": {"_id": None, "total": {"$sum": "$commission"}}},
        ]))
        ref_today = per_ref_agg[0]["total"] if per_ref_agg else 0
        if ref_today >= COMMISSION_PER_REF_LIMIT:
            return

        # Cap to remaining headroom
        remaining_daily   = COMMISSION_DAILY_LIMIT - total_today
        remaining_per_ref = COMMISSION_PER_REF_LIMIT - ref_today
        commission = min(commission, remaining_daily, remaining_per_ref)
        if commission <= 0:
            return

        # Verify sponsor is not blocked
        sponsor = users_col.find_one({"user_id": sponsor_id}, {"blocked": 1, "_id": 0})
        if not sponsor or sponsor.get("blocked"):
            return

        # Atomic insert — DuplicateKeyError on event_id = already handled
        try:
            referral_commissions_col.insert_one({
                "event_id":     event_id,
                "sponsor_id":   sponsor_id,
                "earner_id":    earner_id,
                "earner_name":  earner.get("username", "Unknown"),
                "coins_earned": coins_earned,
                "commission":   commission,
                "source":       source,
                "date":         today,
                "timestamp":    datetime.utcnow(),
            })
        except pymongo.errors.DuplicateKeyError:
            return

        users_col.update_one({"user_id": sponsor_id}, {"$inc": {"coins": commission}})
        # BUG FIX #3: commission milne ke baad sponsor ka user cache clear karo
        # warna 15 seconds tak purana (stale) balance dikhta tha
        _invalidate_user_cache(sponsor_id)
        logger.info(
            "Commission: sponsor=%s earner=%s coins_earned=%s commission=%s source=%s",
            sponsor_id, earner_id, coins_earned, commission, source,
        )

    except Exception as exc:
        logger.error("award_referral_commission error (earner=%s): %s", earner_id, exc)


def _fire_commission(earner_id: int, coins_earned: int, source: str, event_id: str) -> None:
    """Non-blocking wrapper — runs commission logic in a daemon thread."""
    t = threading.Thread(
        target=award_referral_commission,
        args=(earner_id, coins_earned, source, event_id),
        daemon=True,
    )
    t.start()


def send_referral_link(user_id: int) -> bool:
    referral_link = get_referral_link(user_id)
    share_text    = "\U0001f4b0 Earn coins daily by watching ads & completing tasks! \U0001f680 Join now and start earning instantly!"
    share_url     = (
        "https://t.me/share/url"
        f"?url={quote(referral_link, safe='')}"
        f"&text={quote(share_text, safe='')}"
    )
    markup = types.InlineKeyboardMarkup()
    markup.add(types.InlineKeyboardButton("\U0001f4e4 Share Now", url=share_url))
    try:
        bot.send_message(
            user_id,
            "\U0001f465 Invite your friends and earn 30 coins for each referral!\n\n"
            f"Your referral link:\n{referral_link}",
            reply_markup=markup,
            disable_web_page_preview=True,
        )
        return True
    except Exception as exc:
        logger.error("send_referral_link error for %s: %s", user_id, exc)
        return False


def get_or_create_user(user_id: int, username: str, referrer_id=None) -> dict:
    try:
        user = users_col.find_one({"user_id": user_id})
        if not user:
            new_user = {
                "user_id":                user_id,
                "username":               username,
                "coins":                  0,
                "rupees":                 0.0,   # Winnings wallet (UPI withdraw ho sakta hai)
                "entry_wallet":           0.0,   # Entry wallet (sirf tournament fee; withdraw nahi)
                "referred_by":            None,
                "referral_count":         0,
                "task_completions":       {},
                "channel_claims":         {},
                "promo_task_completions": [],
                "last_claim_ts":          "",
                "streak_day":             0,
                "allcomplete_bonus_date": "",
                "ads_today":              0,
                "ads_date":               "",
                "support_count":          0,
                "support_window_start":   "",
                "ip_flagged":             False,
                "fp_flagged":             False,
                "blocked":                False,
                "joined":                 str(date.today()),
            }
            _ref_ok = None
            if referrer_id and str(referrer_id) != str(user_id):
                _ref_ok = users_col.find_one({"user_id": int(referrer_id)}, {"user_id": 1, "_id": 0})
                if _ref_ok:
                    new_user["referred_by"] = str(referrer_id)
            # Pehle user insert karo (unique index user_id par) — sirf jo request insert jeete
            # usi ko referral bonus milega. Pehle bonus pehle diya jata tha, to double /start
            # ya concurrent requests par referrer ko 2x coins + referral_count mil jata tha.
            try:
                users_col.insert_one(new_user)
            except pymongo.errors.DuplicateKeyError:
                return users_col.find_one({"user_id": user_id}) or {}
            if _ref_ok:
                users_col.update_one(
                    {"user_id": int(referrer_id)},
                    {"$inc": {"coins": 30, "referral_count": 1}},
                )
                try:
                    bot.send_message(
                        int(referrer_id),
                        "\U0001f38a *Referral Bonus!*\n\nYou earned 30 coins for inviting a friend!",
                        parse_mode="Markdown",
                    )
                except Exception as notify_exc:
                    logger.warning("Referral notify failed: %s", notify_exc)
            return new_user
        return user
    except Exception as exc:
        logger.error("get_or_create_user error for %s: %s", user_id, exc)
        return {}


def count_task_type_completions_today(
    task_completions: dict, prefix: str, today: str, live_codes: dict
) -> int:
    count = 0
    for tid, info in task_completions.items():
        if tid.startswith(prefix) and isinstance(info, dict):
            if info.get("date") == today and info.get("code") == live_codes.get(tid, ""):
                count += 1
    return count



# ============================================================
# 17. FLASK API ROUTES
# ============================================================

@app.route("/")
def home():
    return jsonify({"status": "ok", "message": "Bot is Running Live!"})


@app.route("/get_user/<int:user_id>")
def get_user_data_api(user_id: int):
    if is_rate_limited(f"getuser_{user_id}", 3):
        return jsonify({"status": "error", "message": "Too many requests. Slow down."}), 429

    # Serve from in-memory cache if fresh (reduces MongoDB load under high traffic)
    cached_resp = _get_user_cache(user_id)
    if cached_resp is not None:
        return jsonify(cached_resp)

    try:
        user = users_col.find_one({"user_id": user_id})
        if not user:
            return jsonify({"status": "error", "message": "User not found."}), 404

        is_blocked = bool(user.get("blocked"))
        # BUG FIX: blocked users used to get literally nothing back but
        # {"status":"blocked"} — so even their own Profile tab (coins,
        # referrals, rank, etc.) couldn't render. Now we still compute and
        # return the read-only profile fields, just flagged as blocked so
        # the frontend can keep every other tab locked out.

        today    = str(date.today())
        ads_date  = user.get("ads_date", "")
        ads_today = user.get("ads_today", 0) if ads_date == today else 0

        # Spin ads aaj kitne dekhe
        spins_date       = user.get("spins_date",       "")
        spins_today      = user.get("spins_today",      0) if spins_date  == today else 0

        # Mining ads aaj kitne dekhe
        m_ads_date       = user.get("mining_ads_date",  "")
        m_ads_today      = user.get("mining_ads_count", 0) if m_ads_date  == today else 0

        # Sab ads ka aaj ka total (earn + spin + mining)
        total_ads_today  = ads_today + spins_today + m_ads_today

        # User ne lifetime mein kitne tournaments join kiye
        tournament_count = tournament_registrations_col.count_documents({"user_id": user_id})

        task_completions = user.get("task_completions", {})
        live_task_codes  = get_live_task_codes()
        completed_today  = []
        verify_completions = {}
        for tid, info in task_completions.items():
            if isinstance(info, dict):
                code_matches = info.get("code") == live_task_codes.get(tid, "")
                if tid in ONE_TIME_TASK_IDS:
                    verify_completions[tid] = {
                        "code": info.get("code", ""),
                        "link": info.get("link", ""),
                    }
                    if code_matches:
                        completed_today.append(tid)
                else:
                    if info.get("date") == today and code_matches:
                        completed_today.append(tid)

        promo_task_completions = user.get("promo_task_completions", [])

        resp = {
            "status":                 "blocked" if is_blocked else "success",
            "coins":                  user.get("coins", 0),
            "leaderboard":            get_leaderboard_cached(),
            "referrals":              get_referral_list(user_id),
            "completed_tasks":        completed_today,
            "verify_completions":     verify_completions,
            "last_claim":             user.get("last_claim_ts", ""),
            "streak_day":             user.get("streak_day", 0),
            "referred_by":            user.get("referred_by", ""),
            "rupees":                 round(float(user.get("rupees", 0.0)), 2),
            "entry_wallet":           round(float(user.get("entry_wallet", 0.0) or 0.0), 2),
            "mining_level":           int(user.get("mining_level", 1)),
            "ads_today":              ads_today,
            "total_ads_today":        total_ads_today,
            "tournament_count":       tournament_count,
            "ads_date":               ads_date,
            "channel_claims":         user.get("channel_claims", {}),
            "promo_task_completions": promo_task_completions,
            "allcomplete_bonus_date": user.get("allcomplete_bonus_date", ""),
            "pending_winner_popup":   user.get("pending_winner_popup", False),
            "pending_winner_prize":   user.get("pending_winner_prize", 0),
            "premium_info":           get_premium_info(user_id),
            "username":               user.get("username", ""),
            "first_name":             user.get("first_name", ""),
        }
        # Cache response — invalidated whenever user data is written.
        # Blocked snapshots aren't cached: as soon as an admin unblocks the
        # user, the very next request must reflect that immediately.
        if not is_blocked:
            _set_user_cache(user_id, resp)
        return jsonify(resp)
    except Exception as exc:
        logger.error("get_user error for %s: %s", user_id, exc)
        return jsonify({"status": "error", "message": "Server error. Please try again."}), 500


@app.route("/ack_winner_popup/<int:user_id>", methods=["POST"])
def ack_winner_popup(user_id: int):
    """Frontend calls this once the winner popup is shown — clears the flag.
    Conditional update: sirf tab clear karo jab flag abhi bhi True ho.
    Isse double-ack harmless hai — coins dobara nahi katenge.
    """
    if is_rate_limited(f"ack_popup_{user_id}", 5):
        return jsonify({"status": "ok"})   # silently ignore rapid-fire calls
    try:
        users_col.update_one(
            {"user_id": user_id, "pending_winner_popup": True},   # ← conditional: sirf agar flag set hai
            {"$set": {"pending_winner_popup": False, "pending_winner_prize": 0}},
        )
    except Exception as exc:
        logger.error("ack_winner_popup error for %s: %s", user_id, exc)
    return jsonify({"status": "ok"})


@app.route("/get_leaderboard")
def get_leaderboard_api():
    try:
        return jsonify({"status": "success", "leaderboard": get_leaderboard_cached()})
    except Exception as exc:
        logger.error("get_leaderboard_api error: %s", exc)
        return jsonify({"status": "error", "message": "Server error."}), 500


# ── DAILY CLAIM AD TOKEN ──────────────────────────────────────────────────
# Frontend calls this FIRST (before showing the ad).
# Returns a short-lived token. claim_daily_api consumes it.
# Token TTL = 10 minutes. Only one active token per user at a time.

DAILY_CLAIM_TOKEN_TTL = 600  # 10 minutes


@app.route("/daily_claim_token/<int:user_id>", methods=["POST"])
def daily_claim_token_api(user_id: int):
    if user_id <= 0:
        return jsonify({"status": "error", "message": "Invalid user ID."}), 400

    if is_rate_limited(f"dct_{user_id}", 15):
        return jsonify({"status": "error", "message": "Please wait a moment before trying again."}), 429

    try:
        user = users_col.find_one({"user_id": user_id}, {"blocked": 1, "last_claim_ts": 1})
        if not user:
            return jsonify({"status": "error", "message": "User not found."}), 404
        if user.get("blocked"):
            return jsonify({"status": "error", "message": "Your account has been blocked."}), 403

        now   = datetime.utcnow()
        last_ts = user.get("last_claim_ts", "")
        if last_ts:
            try:
                last_dt = datetime.fromisoformat(last_ts)
                # 24-hour strict window — date comparison nahi, exact time check
                elapsed = (now - last_dt).total_seconds()
                if elapsed < 86400:
                    next_claim_dt = last_dt + timedelta(hours=24)
                    remaining     = next_claim_dt - now
                    total_secs    = max(0, int(remaining.total_seconds()))
                    h = total_secs // 3600
                    m = (total_secs % 3600) // 60
                    s = total_secs % 60
                    return jsonify({
                        "status":  "error",
                        "message": f"Already claimed! Come back in {h}h {m}m {s}s.",
                        "data":    {
                            "remaining_seconds": total_secs,
                            "next_claim_utc":    next_claim_dt.isoformat(),
                        },
                    }), 400
            except ValueError:
                pass

        # Remove any stale tokens for this user first
        ad_reward_tokens_col.delete_many({"user_id": user_id, "source": "daily_claim"})

        raw_token  = secrets.token_urlsafe(32)
        token_hash = hashlib.sha256(raw_token.encode()).hexdigest()
        expires_at = now + timedelta(seconds=DAILY_CLAIM_TOKEN_TTL)

        ad_reward_tokens_col.insert_one({
            "_id":        token_hash,
            "user_id":    user_id,
            "source":     "daily_claim",
            "created_at": now,
            "expires_at": expires_at,
        })

        logger.debug("Daily claim token issued for user %s", user_id)
        return jsonify({
            "status":     "success",
            "token":      raw_token,
            "expires_in": DAILY_CLAIM_TOKEN_TTL,
        }), 200

    except Exception as exc:
        logger.error("daily_claim_token error for %s: %s", user_id, exc)
        return jsonify({"status": "error", "message": "Server error. Please try again."}), 500


# ── STREAK SYSTEM ─────────────────────────────────────────────────────────
# Days 1-10  → 10 coins/day
# Days 11-20 → 15 coins/day
# Days 21-30 → 20 coins/day
# >48h gap   → streak reset (wapas Day 1)

def get_streak_reward(day: int) -> int:
    if day <= 10:
        return 10
    elif day <= 20:
        return 15
    else:
        return 20


def get_streak_tier(day: int) -> str:
    if day <= 10:
        return "🔥 Tier 1 (Days 1-10)"
    elif day <= 20:
        return "⚡ Tier 2 (Days 11-20)"
    else:
        return "💎 Tier 3 (Days 21-30)"


@app.route("/claim_daily/<int:user_id>", methods=["POST"])
def claim_daily_api(user_id: int):
    if is_rate_limited(f"claim_{user_id}", 60):
        return jsonify({"status": "error", "message": "Please wait before trying again."}), 429
    try:
        user = users_col.find_one({"user_id": user_id})
        if not user:
            return jsonify({"status": "error", "message": "User not found."}), 404
        if user.get("blocked"):
            return jsonify({"status": "error", "message": "Your account has been blocked."}), 403

        data            = request.get_json(silent=True) or {}
        claim_token_raw = data.get("token", "").strip()

        if claim_token_raw:
            token_hash = hashlib.sha256(claim_token_raw.encode()).hexdigest()
            token_doc  = ad_reward_tokens_col.find_one({
                "_id":     token_hash,
                "user_id": user_id,
                "source":  "daily_claim",
            })
            if not token_doc:
                return jsonify({
                    "status":  "error",
                    "message": "Invalid or already used token. Please watch the ad again.",
                }), 403
            if token_doc.get("expires_at") and token_doc["expires_at"] < datetime.utcnow():
                ad_reward_tokens_col.delete_one({"_id": token_hash})
                return jsonify({
                    "status":  "error",
                    "message": "Ad session expired. Please try again.",
                }), 403
            ad_reward_tokens_col.delete_one({"_id": token_hash})

        now        = datetime.utcnow()
        last_ts    = user.get("last_claim_ts", "")
        streak_day = int(user.get("streak_day", 0))

        if last_ts:
            try:
                last_dt = datetime.fromisoformat(last_ts)
                elapsed = (now - last_dt).total_seconds()

                # Already claimed in last 24h
                if elapsed < 86400:
                    next_claim_dt = last_dt + timedelta(hours=24)
                    remaining     = next_claim_dt - now
                    total_secs    = max(0, int(remaining.total_seconds()))
                    h = total_secs // 3600
                    m = (total_secs % 3600) // 60
                    s = total_secs % 60
                    return jsonify({
                        "status":  "error",
                        "message": f"Already claimed! Come back in {h}h {m}m {s}s.",
                        "data":    {
                            "remaining_seconds": total_secs,
                            "next_claim_utc":    next_claim_dt.isoformat(),
                            "streak_day":        streak_day,
                        },
                    }), 400

                # >48h gap — streak toot gayi, wapas Day 1
                if elapsed > 172800:
                    streak_day = 0

            except ValueError:
                streak_day = 0

        # Agla din
        streak_day = (streak_day % 30) + 1
        reward     = get_streak_reward(streak_day)
        tier       = get_streak_tier(streak_day)

        # RACE-CONDITION FIX: the check above (read user, compare last_claim_ts)
        # and the credit below used to be two separate steps — two simultaneous
        # requests could both pass the "not claimed in 24h" check before either
        # one's update landed, and both would credit the reward. This condition
        # is now enforced INSIDE the same atomic update: only a document whose
        # last_claim_ts is still more than 24h old (or absent) matches, so only
        # one of two concurrent requests can possibly succeed.
        cutoff_iso = (now - timedelta(hours=24)).isoformat()
        updated = users_col.find_one_and_update(
            {
                "user_id": user_id,
                "$or": [
                    {"last_claim_ts": {"$exists": False}},
                    {"last_claim_ts": ""},
                    {"last_claim_ts": {"$lt": cutoff_iso}},
                ],
            },
            {
                "$inc": {"coins": reward},
                "$set": {
                    "last_claim_ts": now.isoformat(),
                    "streak_day":    streak_day,
                },
            },
            return_document=True,
        )
        if not updated:
            # Lost the race — a concurrent request already claimed it first.
            return jsonify({
                "status":  "error",
                "message": "Already claimed! Come back later.",
            }), 400

        _invalidate_user_cache(user_id)
        return jsonify({
            "status":  "success",
            "message": f"Day {streak_day} streak! +{reward} coins added! {tier}",
            "data":    {
                "bonus":      reward,
                "streak_day": streak_day,
                "tier":       tier,
            },
        })
    except Exception as exc:
        logger.error("claim_daily error for %s: %s", user_id, exc)
        return jsonify({"status": "error", "message": "Server error. Please try again."}), 500


@app.route("/claim_allcomplete_bonus/<int:user_id>", methods=["POST"])
def claim_allcomplete_bonus_api(user_id: int):
    if is_rate_limited(f"allbonus_{user_id}", 30):
        return jsonify({"status": "error", "message": "Please wait before trying again."}), 429

    try:
        user = users_col.find_one({"user_id": user_id})
        if not user:
            return jsonify({"status": "error", "message": "User not found."}), 404
        if user.get("blocked"):
            return jsonify({"status": "error", "message": "Your account has been blocked."}), 403

        today = str(date.today())

        if user.get("allcomplete_bonus_date") == today:
            return jsonify({
                "status":  "error",
                "message": "All-tasks bonus already claimed today! Come back tomorrow.",
            }), 400

        last_ts    = user.get("last_claim_ts", "")
        daily_done = False
        if last_ts:
            try:
                last_dt = datetime.fromisoformat(last_ts)
                if last_dt.date().isoformat() == today:
                    daily_done = True
            except ValueError:
                pass
        if not daily_done:
            return jsonify({"status": "error", "message": "Claim your daily bonus first!"}), 400

        ads_date  = user.get("ads_date", "")
        ads_today = user.get("ads_today", 0) if ads_date == today else 0
        if ads_today < MAX_ADS_PER_DAY:
            return jsonify({
                "status":  "error",
                "message": f"Watch {MAX_ADS_PER_DAY - ads_today} more ad(s) to complete all tasks!",
            }), 400

        task_completions = user.get("task_completions", {})
        live_codes       = get_live_task_codes()
        yt_done  = count_task_type_completions_today(task_completions, "yt",  today, live_codes)
        web_done = count_task_type_completions_today(task_completions, "web", today, live_codes)

        if yt_done < MAX_YT_TASKS_PER_DAY:
            return jsonify({
                "status":  "error",
                "message": f"Complete {MAX_YT_TASKS_PER_DAY - yt_done} more YouTube task(s) first!",
            }), 400
        if web_done < MAX_WEB_TASKS_PER_DAY:
            return jsonify({
                "status":  "error",
                "message": f"Complete {MAX_WEB_TASKS_PER_DAY - web_done} more website task(s) first!",
            }), 400

        # Atomic claim: sirf ek request is date ko bonus le sakti hai (concurrent requests safe)
        _claim = users_col.update_one(
            {"user_id": user_id, "allcomplete_bonus_date": {"$ne": today}},
            {"$inc": {"coins": ALL_TASKS_BONUS}, "$set": {"allcomplete_bonus_date": today}},
        )
        if _claim.modified_count == 0:
            return jsonify({
                "status":  "error",
                "message": "All-tasks bonus already claimed today! Come back tomorrow.",
            }), 400
        _invalidate_user_cache(user_id)
        logger.info("All-tasks bonus of %s coins credited to user %s", ALL_TASKS_BONUS, user_id)
        return jsonify({
            "status":  "success",
            "message": f"\U0001f389 All tasks complete! Bonus {ALL_TASKS_BONUS} coins credited!",
            "data":    {"bonus": ALL_TASKS_BONUS},
        })
    except Exception as exc:
        logger.error("claim_allcomplete_bonus error for %s: %s", user_id, exc)
        return jsonify({"status": "error", "message": "Server error. Please try again."}), 500


# ============================================================
# WITHDRAW — REFERRAL_ACTIVE env var se control hota hai
# ============================================================

@app.route("/withdraw", methods=["POST"])
def withdraw_api():
    """Wrapper: ek user ke liye ek waqt mein sirf ek withdrawal request process hogi."""
    _body = request.get_json(silent=True) or {}
    try:
        _lock_uid = int(_body.get("user_id") or 0)
    except (TypeError, ValueError):
        _lock_uid = 0
    if not _lock_uid:
        return _withdraw_impl()
    _lock_key = f"wd_{_lock_uid}"
    if not acquire_db_lock(_lock_key, 30):
        return jsonify({"status": "error", "message": "Aapki request process ho rahi hai. Thoda wait karo."}), 429
    try:
        return _withdraw_impl()
    finally:
        release_db_lock(_lock_key)


def _withdraw_impl():
    data = request.get_json(silent=True)
    if not data:
        return jsonify({"status": "error", "message": "No data received."}), 400

    user_id_raw      = data.get("user_id")
    # Quick in-memory rate-limit before any DB work (complements DB cooldown)
    try:
        _uid_for_rl = int(user_id_raw or 0)
        if _uid_for_rl and is_rate_limited(f"withdraw_{_uid_for_rl}", 30):
            return jsonify({"status": "error", "message": "Too many requests. Please wait."}), 429
    except (TypeError, ValueError):
        pass
    requested_amount = data.get("amount")

    method_raw      = sanitize_text(data.get("method", "upi")).lower().strip()
    payment_address = sanitize_text(
        data.get("payment_address", "") or data.get("upi_id", ""), max_length=256
    )

    METHOD_ALIASES = {
        "upi":           "upi",
        "google":        "google_redeem",
        "google_redeem": "google_redeem",
    }
    method = METHOD_ALIASES.get(method_raw)
    if not method:
        return jsonify({"status": "error", "message": "Invalid withdrawal method."}), 400

    if not user_id_raw or requested_amount is None:
        return jsonify({"status": "error", "message": "Missing required fields."}), 400

    try:
        user_id          = int(user_id_raw)
        requested_amount = int(requested_amount)
    except (ValueError, TypeError):
        return jsonify({"status": "error", "message": "Invalid user ID or amount."}), 400

    if requested_amount <= 0:
        return jsonify({"status": "error", "message": "Amount cannot be zero or negative."}), 400
    _min_wd  = PREMIUM_MIN_WITHDRAW if is_premium(user_id) else MIN_WITHDRAW
    if requested_amount < _min_wd:
        return jsonify({"status": "error", "message": f"Minimum withdrawal is {_min_wd} coins."}), 400
    if requested_amount > MAX_WITHDRAW:
        return jsonify({"status": "error", "message": "Amount exceeds maximum limit."}), 400

    if method == "upi":
        upi_pattern = re.compile(r"^[a-zA-Z0-9.\-_]{2,256}@[a-zA-Z]{2,64}$")
        if not payment_address or not upi_pattern.match(payment_address):
            return jsonify({
                "status":  "error",
                "message": "Invalid UPI ID format. (Example: name@upi)",
            }), 400
    elif method == "google_redeem":
        payment_address = "via_telegram"

    # MongoDB-backed withdrawal cooldown — server restart se reset nahi hoga
    _last_wd = withdrawals_col.find_one(
        {"user_id": user_id},
        sort=[("timestamp", -1)],
        projection={"timestamp": 1},
    )
    if _last_wd and _last_wd.get("timestamp"):
        _wd_elapsed = (datetime.utcnow() - _last_wd["timestamp"]).total_seconds()
        if _wd_elapsed < WITHDRAW_COOLDOWN:
            _wd_remaining_h = int((WITHDRAW_COOLDOWN - _wd_elapsed) // 3600)
            _wd_remaining_m = int(((WITHDRAW_COOLDOWN - _wd_elapsed) % 3600) // 60)
            return jsonify({
                "status":  "error",
                "message": f"One withdrawal per day allowed. Try again in {_wd_remaining_h}h {_wd_remaining_m}m.",
            }), 429

    # ── Referral check (/togglereferral se live on/off) ─────────────────────
    if get_feature_config().get("referral_active", REFERRAL_ACTIVE):
        _ref_user    = users_col.find_one({"user_id": user_id}, {"referral_count": 1, "_id": 0})
        ref_count    = _ref_user.get("referral_count", 0) if _ref_user else 0
        _ref_needed  = PREMIUM_REFERRAL_NEEDED if is_premium(user_id) else 5
        if ref_count < _ref_needed:
            return jsonify({
                "status":  "error",
                "message": f"You need {_ref_needed - ref_count} more referral(s) to unlock withdrawal.",
            }), 400

    # ── Withdrawal Duplicate Guard — ek pending request hote hue doosra nahi jayega ──
    _existing_pending = withdrawals_col.find_one({"user_id": user_id, "status": "Pending \u23f3"})
    if _existing_pending:
        return jsonify({
            "status":  "error",
            "message": "Aapki ek withdrawal request already pending hai. Pehle approve/reject hone ka wait karo.",
        }), 400

    try:
        result = users_col.find_one_and_update(
            {"user_id": user_id, "coins": {"$gte": requested_amount}, "blocked": {"$ne": True}},
            {"$inc": {"coins": -requested_amount}},
            return_document=True,
        )
        if result is not None:
            _invalidate_user_cache(user_id)
        if result is None:
            user = users_col.find_one({"user_id": user_id})
            if not user:
                return jsonify({"status": "error", "message": "User not found."}), 404
            if user.get("blocked"):
                return jsonify({"status": "error", "message": "Your account has been blocked."}), 403
            return jsonify({
                "status":  "error",
                "message": f"Insufficient balance. You have {user.get('coins', 0)} coins.",
            }), 400

        inr_value = requested_amount * 0.02

        METHOD_LABELS = {
            "upi":           "\U0001f3e6 UPI",
            "usdt_trc20":    "\U0001f48e USDT TRC20",
            "google_redeem": "\U0001f381 Google Play",
        }
        method_label = METHOD_LABELS.get(method, method)

        now_utc    = datetime.utcnow()
        IST_OFFSET = timedelta(hours=5, minutes=30)
        now_ist    = now_utc + IST_OFFSET
        withdrawal = {
            "user_id":         user_id,
            "method":          method,
            "payment_address": payment_address,
            "upi_id":          payment_address,
            "amount":          requested_amount,
            "inr_value":       inr_value,
            "status":          "Pending \u23f3",
            "timestamp":       now_utc,
            "date":            now_ist.strftime("%d %b %Y, %I:%M %p IST"),
        }
        try:
            withdrawals_col.insert_one(withdrawal)
        except Exception as ins_exc:
            # Coins kat chuke the par request save nahi hui — coins wapas do
            logger.error("withdraw insert failed for %s, refunding %s: %s", user_id, requested_amount, ins_exc)
            users_col.update_one({"user_id": user_id}, {"$inc": {"coins": requested_amount}})
            _invalidate_user_cache(user_id)
            return jsonify({"status": "error", "message": "Server error. Aapke coins safe hain, dobara try karo."}), 500

        addr_display  = payment_address if payment_address != "via_telegram" else "Telegram DM"
        tg_username   = md_safe(result.get("username") or "")
        username_line = ""
        if method == "google_redeem":
            username_line = f"Username: @{tg_username}\n" if tg_username else "Username: _(not set)_\n"

        try:
            bot.send_message(
                ADMIN_ID,
                f"\U0001f4b8 *New Withdrawal Request*\n\n"
                f"User ID: `{user_id}`\n"
                f"{username_line}"
                f"Method: {method_label}\n"
                f"Address: `{addr_display}`\n"
                f"Requested: `{requested_amount}` coins (\u20b9{inr_value:.2f})\n"
                f"Remaining Balance: `{result.get('coins', 0)}` coins\n"
                f"Date: {withdrawal['date']}",
                parse_mode="Markdown",
            )
        except Exception as notify_exc:
            logger.warning("Admin notify failed for withdrawal: %s", notify_exc)

        return jsonify({"status": "success", "message": "Withdrawal request submitted successfully!"})

    except Exception as exc:
        logger.error("withdraw_api critical error for %s: %s", user_id, exc)
        return jsonify({"status": "error", "message": "Server error. Please try again."}), 500


@app.route("/task_visit", methods=["POST"])
def task_visit_api():
    """Web task ka link khula — server par aaj ka visit time record karo (verify ke liye zaroori)."""
    data = request.get_json(silent=True) or {}
    try:
        user_id = int(data.get("user_id", 0))
    except (TypeError, ValueError):
        return jsonify({"status": "ok"})
    task_id = sanitize_text(data.get("task_id", "")).lower()
    if not user_id or task_id not in WEB_TASK_IDS:
        return jsonify({"status": "ok"})
    try:
        now = datetime.utcnow()
        day_start = now.replace(hour=0, minute=0, second=0, microsecond=0)
        field = f"task_visits.{task_id}"
        # Aaj ka pehla visit hi rakho (baar baar click se timer reset na ho)
        users_col.update_one(
            {"user_id": user_id, "$or": [{field: {"$exists": False}}, {field: {"$lt": day_start}}]},
            {"$set": {field: now}},
        )
    except Exception as exc:
        logger.error("task_visit error for %s: %s", user_id, exc)
    return jsonify({"status": "ok"})


@app.route("/verify_task", methods=["POST"])
def verify_task_api():
    data = request.get_json(silent=True)
    if not data:
        return jsonify({"status": "error", "message": "No data received."}), 400

    try:
        user_id = int(data.get("user_id"))
    except (TypeError, ValueError):
        return jsonify({"status": "error", "message": "Invalid user ID."}), 400

    task_id      = sanitize_text(data.get("task_id", "")).lower()
    user_code    = sanitize_text(data.get("code", "")).upper()
    sponsor_link = sanitize_text(data.get("link", ""), max_length=512)

    if not task_id or not user_code:
        return jsonify({"status": "error", "message": "Missing task ID or code."}), 400
    if task_id not in VALID_TASK_IDS:
        return jsonify({"status": "error", "message": "Invalid task ID."}), 400

    # BUG FIX: web_tasks_active tha sirf frontend-enforced — is endpoint mein
    # koi check hi nahi tha, isliye lock UI ke bawajood koi bhi seedha
    # /verify_task call karke reward le sakta tha. Ab yahan bhi backend-side
    # se block karte hain (VALID_TASK_IDS ke andar sirf web-visit task ids
    # ko is gate se guzarna chahiye).
    if task_id in WEB_TASK_IDS and not get_feature_config().get("web_tasks_active", True):
        return jsonify({"status": "error", "message": "Web tasks are currently disabled."}), 400

    _u = users_col.find_one({"user_id": user_id}, {"blocked": 1})
    if _u and _u.get("blocked"):
        return jsonify({"status": "error", "message": "Your account has been suspended."}), 403

    if is_task_attempt_blocked(user_id, task_id):
        return jsonify({
            "status":  "error",
            "message": f"Too many wrong attempts. Wait {TASK_FAIL_COOLDOWN // 60} minute(s) before retrying.",
        }), 429

    if is_rate_limited(f"task_{user_id}_{task_id}", 10):
        return jsonify({"status": "error", "message": "Please wait 10 seconds before trying again."}), 429

    # ── Idempotency Lock — double-tap / network retry se duplicate reward nahi milega ──
    _idem_key = f"task_{user_id}_{task_id}"
    if not _acquire_task_lock(_idem_key):
        return jsonify({"status": "error", "message": "Request already being processed. Please wait."}), 429

    reward = TASK_REWARDS.get(task_id)
    if reward is None:
        return jsonify({"status": "error", "message": "Invalid task ID."}), 400

    correct_code = get_live_task_codes().get(task_id, "").upper()
    if user_code != correct_code:
        record_task_fail(user_id, task_id)
        _release_task_lock(_idem_key)
        return jsonify({"status": "error", "message": "Incorrect code! Please try again."}), 400

    try:
        user = users_col.find_one({"user_id": user_id})
        if not user:
            _release_task_lock(_idem_key)
            return jsonify({"status": "error", "message": "User not found."}), 404
        if user.get("blocked"):
            _release_task_lock(_idem_key)
            return jsonify({"status": "error", "message": "Your account has been blocked."}), 403

        today            = str(date.today())
        task_completions = user.get("task_completions", {})
        live_codes       = get_live_task_codes()
        existing         = task_completions.get(task_id, {})

        # Web task: aaj link khola hona chahiye aur kam se kam 15 sec guzre hon (code share karke skip na ho)
        if task_id in WEB_TASK_IDS:
            _vt = (user.get("task_visits") or {}).get(task_id)
            _now = datetime.utcnow()
            if not isinstance(_vt, datetime) or _vt < _now.replace(hour=0, minute=0, second=0, microsecond=0):
                _release_task_lock(_idem_key)
                return jsonify({"status": "error", "message": "Pehle 'Visit Site' dabao aur site khol kar code lo."}), 400
            if (_now - _vt).total_seconds() < 15:
                _release_task_lock(_idem_key)
                return jsonify({"status": "error", "message": "Site par thoda ruko, code milne ke baad verify karo."}), 400

        if task_id in ONE_TIME_TASK_IDS:
            if isinstance(existing, dict) and existing.get("code") == correct_code:
                _check_and_flag_already_done(user_id, task_id)
                _release_task_lock(_idem_key)
                return jsonify({"status": "error", "message": "You have already completed this task!"}), 400
        else:
            if (
                isinstance(existing, dict)
                and existing.get("date") == today
                and existing.get("code") == correct_code
            ):
                _check_and_flag_already_done(user_id, task_id)
                _release_task_lock(_idem_key)
                return jsonify({
                    "status":  "error",
                    "message": "Task already completed today! Come back tomorrow.",
                }), 400

        if task_id.startswith("yt"):
            done_today = count_task_type_completions_today(task_completions, "yt", today, live_codes)
            if done_today >= MAX_YT_TASKS_PER_DAY:
                _release_task_lock(_idem_key)
                return jsonify({
                    "status":  "error",
                    "message": f"Daily YouTube task limit reached ({MAX_YT_TASKS_PER_DAY}/{MAX_YT_TASKS_PER_DAY}). Come back tomorrow!",
                }), 400
        elif task_id.startswith("web"):
            done_today = count_task_type_completions_today(task_completions, "web", today, live_codes)
            if done_today >= MAX_WEB_TASKS_PER_DAY:
                _release_task_lock(_idem_key)
                return jsonify({
                    "status":  "error",
                    "message": f"Daily website task limit reached ({MAX_WEB_TASKS_PER_DAY}/{MAX_WEB_TASKS_PER_DAY}). Come back tomorrow!",
                }), 400

        completion_field = f"task_completions.{task_id}"
        if task_id in ONE_TIME_TASK_IDS:
            guard_filter = {
                "user_id": user_id, "blocked": {"$ne": True},
                "$or": [
                    {completion_field: {"$exists": False}},
                    {f"{completion_field}.code": {"$ne": correct_code}},
                ],
            }
        else:
            guard_filter = {
                "user_id": user_id, "blocked": {"$ne": True},
                "$or": [
                    {completion_field: {"$exists": False}},
                    {f"{completion_field}.date": {"$ne": today}},
                    {f"{completion_field}.code": {"$ne": correct_code}},
                ],
            }

        completion_record = {"date": today, "code": correct_code}
        if sponsor_link:
            completion_record["link"] = sponsor_link

        # ── Premium bonus: +25% task reward ──────────────────────────────
        premium_bonus = 0
        if is_premium(user_id):
            premium_bonus = int(reward * PREMIUM_TASK_BONUS_PCT / 100)
            reward += premium_bonus
        # ─────────────────────────────────────────────────────────────────

        upd = users_col.update_one(
            guard_filter,
            {"$inc": {"coins": reward}, "$set": {completion_field: completion_record}},
        )
        if upd.modified_count == 0:
            _check_and_flag_already_done(user_id, task_id)
            _release_task_lock(_idem_key)
            return jsonify({"status": "error", "message": "Task already completed."}), 400

        _release_task_lock(_idem_key)
        _invalidate_user_cache(user_id)
        clear_task_fail_counter(user_id, task_id)
        # Referral commission — non-blocking, 10% to sponsor
        _fire_commission(user_id, reward, "task", f"task_{user_id}_{task_id}_{today}_{correct_code}")
        _prem_msg = f" (+{premium_bonus} 👑 Premium Bonus!)" if premium_bonus > 0 else ""
        return jsonify({
            "status":  "success",
            "message": f"{reward} coins added to your balance!{_prem_msg}",
            "data":    {"reward": reward, "premium_bonus": premium_bonus},
        })
    except Exception as exc:
        _release_task_lock(_idem_key)
        logger.error("verify_task error for %s: %s", user_id, exc)
        return jsonify({"status": "error", "message": "Server error."}), 500


# ============================================================
# AD REWARD SYSTEM
# ============================================================

def create_ad_claim_token(user_id: int) -> tuple[dict, int]:
    if user_id <= 0:
        return {"status": "error", "message": "Invalid user ID."}, 400
    try:
        user = users_col.find_one({"user_id": user_id})
        if not user:
            return {"status": "error", "message": "User not found."}, 404
        if user.get("blocked"):
            return {"status": "error", "message": "Your account has been blocked."}, 403

        last_ad_claim = user.get("last_ad_claim_at")
        if last_ad_claim:
            try:
                last_ad_claim_dt = datetime.fromisoformat(last_ad_claim)
                if datetime.utcnow() - last_ad_claim_dt < timedelta(seconds=AD_COOLDOWN_SECONDS):
                    return {"status": "error", "message": f"Please wait {AD_COOLDOWN_SECONDS} seconds before watching the next ad."}, 429
            except ValueError:
                pass

        today     = str(date.today())
        ads_date  = user.get("ads_date", "")
        ads_today = user.get("ads_today", 0) if ads_date == today else 0

        if ads_today >= MAX_ADS_PER_DAY:
            return {
                "status":  "error",
                "message": f"Daily ad limit reached ({MAX_ADS_PER_DAY}/{MAX_ADS_PER_DAY}). Come back tomorrow!",
                "data":    {"ads_done": ads_today, "ads_total": MAX_ADS_PER_DAY, "remaining": 0},
            }, 400

        # Ek waqt mein ek hi valid ad-token — purane tokens bank karke ek saath claim na ho sakein
        ad_reward_tokens_col.delete_many({"user_id": user_id, "source": "sdk_ad"})
        raw_token  = secrets.token_urlsafe(32)
        token_hash = hashlib.sha256(raw_token.encode()).hexdigest()
        expires_at = datetime.utcnow() + timedelta(seconds=AD_CLAIM_TOKEN_TTL_SECONDS)
        ad_reward_tokens_col.insert_one({
            "_id":        token_hash,
            "user_id":    user_id,
            "created_at": datetime.utcnow(),
            "expires_at": expires_at,
            "source":     "sdk_ad",
        })
        return {"status": "success", "token": raw_token, "expires_in": AD_CLAIM_TOKEN_TTL_SECONDS}, 200
    except Exception as exc:
        logger.error("create_ad_claim_token error for %s: %s", user_id, exc)
        return {"status": "error", "message": "Server error."}, 500


def manual_ad_reward(user_id: int, claim_token: str) -> tuple[dict, int]:
    if user_id <= 0:
        return {"status": "error", "message": "Invalid user ID."}, 400
    if not claim_token:
        return {"status": "error", "message": "Ad verification token missing."}, 400
    try:
        token_hash = hashlib.sha256(claim_token.encode()).hexdigest()
        token_doc  = ad_reward_tokens_col.find_one_and_delete({"_id": token_hash, "user_id": user_id})
        if not token_doc:
            return {"status": "error", "message": "Invalid or already used ad token."}, 403
        if token_doc.get("expires_at") and token_doc["expires_at"] < datetime.utcnow():
            return {"status": "error", "message": "Ad token expired. Please watch another ad."}, 403

        user = users_col.find_one({"user_id": user_id})
        if not user:
            return {"status": "error", "message": "User not found."}, 404
        if user.get("blocked"):
            return {"status": "error", "message": "Your account has been blocked."}, 403

        last_ad_claim = user.get("last_ad_claim_at")
        if last_ad_claim:
            try:
                last_ad_claim_dt = datetime.fromisoformat(last_ad_claim)
                if datetime.utcnow() - last_ad_claim_dt < timedelta(seconds=AD_COOLDOWN_SECONDS):
                    return {"status": "error", "message": f"Please wait {AD_COOLDOWN_SECONDS} seconds before claiming the next ad reward."}, 429
            except ValueError:
                pass

        today     = str(date.today())
        ads_date  = user.get("ads_date", "")
        ads_today = user.get("ads_today", 0) if ads_date == today else 0

        if ads_today >= MAX_ADS_PER_DAY:
            return {
                "status":  "error",
                "message": f"Daily ad limit reached ({MAX_ADS_PER_DAY}/{MAX_ADS_PER_DAY}). Come back tomorrow!",
                "data":    {"ads_done": ads_today, "ads_total": MAX_ADS_PER_DAY, "remaining": 0},
            }, 400

        # Premium: 2x ad coins
        _ad_reward  = PREMIUM_AD_REWARD if is_premium(user_id) else AD_COIN_REWARD
        _now_dt     = datetime.utcnow()
        _cooldown_ok = {"$or": [
            {"last_ad_claim_at": {"$exists": False}},
            {"last_ad_claim_at": {"$lt": (_now_dt - timedelta(seconds=AD_COOLDOWN_SECONDS)).isoformat()}},
        ]}
        # Atomic: daily limit + ad cooldown DB-level par enforce — concurrent claims se
        # coins double nahi honge. Case A: aaj ka counter chal raha hai.
        _upd = users_col.find_one_and_update(
            {"user_id": user_id, "blocked": {"$ne": True}, "ads_date": today,
             "ads_today": {"$lt": MAX_ADS_PER_DAY}, **_cooldown_ok},
            {"$inc": {"coins": _ad_reward, "ads_today": 1},
             "$set": {"last_ad_claim_at": _now_dt.isoformat()}},
            return_document=True,
        )
        # Case B: naya din — counter 1 se shuru
        if _upd is None:
            _upd = users_col.find_one_and_update(
                {"user_id": user_id, "blocked": {"$ne": True}, "ads_date": {"$ne": today}, **_cooldown_ok},
                {"$inc": {"coins": _ad_reward},
                 "$set": {"ads_date": today, "ads_today": 1, "last_ad_claim_at": _now_dt.isoformat()}},
                return_document=True,
            )
        if _upd is None:
            # Kisi concurrent request ne pehle claim kar liya (limit ya cooldown)
            return {"status": "error", "message": f"Please wait {AD_COOLDOWN_SECONDS} seconds before claiming the next ad reward."}, 429
        done        = int(_upd.get("ads_today", 1))
        remaining   = MAX_ADS_PER_DAY - done
        ad_event_id = f"ad_{user_id}_{today}_{done}"
        _invalidate_user_cache(user_id)
        # Referral commission — non-blocking, 10% to sponsor
        _fire_commission(user_id, _ad_reward, "ad", ad_event_id)
        _prem_tag = " 👑 (Premium 2x!)" if _ad_reward > AD_COIN_REWARD else ""
        return {
            "status":  "success",
            "message": f"{_ad_reward} coins earned{_prem_tag} ({done}/{MAX_ADS_PER_DAY} ads watched today)",
            "data":    {"reward": _ad_reward, "ads_done": done, "ads_total": MAX_ADS_PER_DAY, "remaining": remaining},
        }, 200
    except Exception as exc:
        logger.error("manual_ad_reward error for %s: %s", user_id, exc)
        return {"status": "error", "message": "Server error."}, 500


@app.route("/claim_ad/<int:user_id>", methods=["POST"])
def claim_ad_api(user_id: int):
    data = request.get_json(silent=True) or {}
    payload, status_code = manual_ad_reward(user_id, (data.get("token") or "").strip())
    return jsonify(payload), status_code


@app.route("/ad_claim_token/<int:user_id>", methods=["POST"])
def ad_claim_token_api(user_id: int):
    payload, status_code = create_ad_claim_token(user_id)
    return jsonify(payload), status_code


# ============================================================
# CHANNEL CLAIM
# ============================================================

def get_sponsor_link(slot_id: str) -> str:
    """Admin ne /setsponsor se jo trusted link set kiya (config.js ke link se match hona chahiye)."""
    try:
        doc = config_col.find_one({"_id": "sponsor_links"}) or {}
        return str((doc.get("links") or {}).get(slot_id, "") or "")
    except Exception:
        return ""


@app.route("/claim_channel", methods=["POST"])
def claim_channel_api():
    data = request.get_json(silent=True)
    if not data:
        return jsonify({"status": "error", "message": "No data received."}), 400

    try:
        user_id = int(data.get("user_id"))
    except (TypeError, ValueError):
        return jsonify({"status": "error", "message": "Invalid user ID."}), 400

    channel_id   = sanitize_text(data.get("channel_id", "")).lower()
    channel_url  = sanitize_text(data.get("channel_url", ""), max_length=500)
    # BUG FIX #4: claimed_link read karo — sponsor slots ke liye link-change
    # detection enable karta hai (slot1/slot2 ke liye object store hoga, baki ke liye True)
    claimed_link = sanitize_text(data.get("claimed_link", ""), max_length=500)

    if channel_id not in CHANNEL_IDS:
        return jsonify({"status": "error", "message": "Invalid channel."}), 400
    if channel_id in ("slot3", "slot4"):
        # Ye slots code-verify (/verify_task) se chalte hain — yahan se bina code reward nahi milega
        return jsonify({"status": "error", "message": "Is slot ke liye code verify karo."}), 400

    if is_rate_limited(f"channel_{user_id}_{channel_id}", 10):
        return jsonify({"status": "error", "message": "Please wait a moment."}), 429

    _u = users_col.find_one({"user_id": user_id}, {"blocked": 1})
    if _u and _u.get("blocked"):
        return jsonify({"status": "error", "message": "Your account has been suspended."}), 403

    try:
        user = users_col.find_one({"user_id": user_id})
        if not user:
            return jsonify({"status": "error", "message": "User not found."}), 404
        if user.get("blocked"):
            return jsonify({"status": "error", "message": "Your account has been blocked."}), 403

        channel_claims = user.get("channel_claims", {})
        existing_claim = channel_claims.get(channel_id)

        # BUG FIX #4: Sponsor slots (slot1/slot2) ke liye link-change detection:
        # Agar admin ne sponsor link change ki ho toh user dobara claim kar sake.
        # Official channels (official/channel2/channel3) ke liye simple True check.
        if existing_claim:
            if channel_id in ("slot1", "slot2"):
                # Pehle claim ki link nikalo
                if isinstance(existing_claim, dict):
                    claimed_link_in_db = existing_claim.get("claimed_link", "")
                else:
                    # Purana boolean True format — treat as claimed with any link
                    claimed_link_in_db = ""
                # Agar link same hai (ya naya link nahi aaya) toh already claimed
                # Link-change sirf SERVER ke trusted link (/setsponsor) se maani jati hai —
                # client ka claimed_link badal kar baar baar claim karna ab possible nahi.
                _srv_link = get_sponsor_link(channel_id)
                if not _srv_link or not claimed_link_in_db or claimed_link_in_db == _srv_link:
                    return jsonify({"status": "error", "message": "Reward already claimed for this channel! \u2705"}), 400
                # Link change hui hai — allow re-claim, lekin spam rokne ke liye
                # do re-claims ke beech kam se kam 6 ghante ka gap zaroori hai.
                _prev_at = existing_claim.get("claimed_at") if isinstance(existing_claim, dict) else None
                if _prev_at:
                    try:
                        if datetime.utcnow() - datetime.fromisoformat(_prev_at) < timedelta(hours=6):
                            return jsonify({"status": "error", "message": "Reward already claimed for this channel! \u2705"}), 400
                    except ValueError:
                        pass
            else:
                return jsonify({"status": "error", "message": "Reward already claimed for this channel! \u2705"}), 400

        # Official Telegram channels ke liye membership verify karna ZAROORI hai —
        # pehle channel_url khali bhejne par verification skip ho jata tha.
        if channel_id in OFFICIAL_CHANNEL_MAP:
            # Server-side username — fake/own channel URL se claim nahi hoga
            ch_username = OFFICIAL_CHANNEL_MAP[channel_id]
            if not verify_channel_membership(ch_username, user_id):
                return jsonify({
                    "status":  "not_joined",
                    "message": "Please join the channel first, then tap Retry!",
                }), 400
        elif channel_url or get_sponsor_link(channel_id):
            # Trusted server link ho to wahi verify hota hai, warna client ka URL
            ch_username = extract_channel_username(get_sponsor_link(channel_id) or channel_url)
            if ch_username:
                is_member = verify_channel_membership(ch_username, user_id)
                if not is_member:
                    return jsonify({
                        "status":  "not_joined",
                        "message": "Please join the channel first, then tap Retry!",
                    }), 400

        reward = CHANNEL_REWARDS.get(channel_id, CHANNEL_REWARD_PER_CHANNEL)

        # BUG FIX #4: Sponsor slots ke liye claimed_link object save karo,
        # baki channels ke liye simple True store karo.
        _store_link = get_sponsor_link(channel_id) or claimed_link
        if channel_id in ("slot1", "slot2") and _store_link:
            claim_value = {"claimed_link": _store_link, "claimed_at": datetime.utcnow().isoformat()}
        else:
            claim_value = True

        # Atomic claim: jo state humne upar padhi thi wahi ho tabhi credit — do parallel
        # requests mein se sirf ek jeetegi (pehle read-then-write tha, double credit possible).
        _field = f"channel_claims.{channel_id}"
        _claim_filter = {"user_id": user_id, "blocked": {"$ne": True}}
        if existing_claim:
            _claim_filter[_field] = existing_claim          # relink case: wahi purani value
        else:
            _claim_filter[_field] = {"$exists": False}      # pehli baar
        _res = users_col.update_one(
            _claim_filter,
            {"$inc": {"coins": reward}, "$set": {_field: claim_value}},
        )
        if _res.modified_count == 0:
            return jsonify({"status": "error", "message": "Reward already claimed for this channel! \u2705"}), 400
        _invalidate_user_cache(user_id)
        return jsonify({
            "status":  "success",
            "message": f"{reward} coins credited for joining the channel!",
            "data":    {"reward": reward},
        })
    except Exception as exc:
        logger.error("claim_channel error for %s: %s", user_id, exc)
        return jsonify({"status": "error", "message": "Server error."}), 500


# ============================================================
# PROMOTION TASKS
# ============================================================

@app.route("/get_promo_tasks", methods=["GET"])
def get_promo_tasks_api():
    try:
        tasks = list(promo_tasks_col.find({"active": True}, {"_id": 0}))
        return jsonify({"status": "success", "tasks": tasks})
    except Exception as exc:
        logger.error("get_promo_tasks error: %s", exc)
        return jsonify({"status": "error", "message": "Server error."}), 500


@app.route("/claim_promo_task", methods=["POST"])
def claim_promo_task_api():
    data = request.get_json(silent=True)
    if not data:
        return jsonify({"status": "error", "message": "No data received."}), 400

    try:
        user_id = int(data.get("user_id"))
    except (TypeError, ValueError):
        return jsonify({"status": "error", "message": "Invalid user ID."}), 400

    task_id = sanitize_text(data.get("task_id", "")).strip().lower()
    if not task_id:
        return jsonify({"status": "error", "message": "Missing task ID."}), 400

    if is_rate_limited(f"promo_task_{user_id}_{task_id}", 15):
        return jsonify({"status": "error", "message": "Please wait a moment before trying again."}), 429

    try:
        # Fetch task first — cheap, no atomicity needed
        task = promo_tasks_col.find_one({"task_id": task_id, "active": True})
        if not task:
            return jsonify({"status": "error", "message": "Promotion task not found or no longer active."}), 404

        reward = task.get("reward", PROMO_TASK_REWARD)

        # Atomic claim: update only if user is NOT blocked AND task NOT already claimed
        # Prevents double-credit under concurrent requests
        result = users_col.find_one_and_update(
            {
                "user_id":               user_id,
                "blocked":               {"$ne": True},
                "promo_task_completions": {"$ne": task_id},
            },
            {"$inc": {"coins": reward}, "$addToSet": {"promo_task_completions": task_id}},
            projection={"_id": 1},
        )
        if result is None:
            # Determine exact reason for failure
            existing = users_col.find_one(
                {"user_id": user_id},
                {"blocked": 1, "promo_task_completions": 1, "_id": 0},
            )
            if not existing:
                return jsonify({"status": "error", "message": "User not found."}), 404
            if existing.get("blocked"):
                return jsonify({"status": "error", "message": "Your account has been blocked."}), 403
            if task_id in existing.get("promo_task_completions", []):
                return jsonify({"status": "error", "message": "You have already completed this promotion task!"}), 400
            return jsonify({"status": "error", "message": "Server error."}), 500

        _invalidate_user_cache(user_id)
        return jsonify({
            "status":  "success",
            "message": f"{reward} coins added for completing the promotion task!",
            "data":    {"reward": reward},
        })
    except Exception as exc:
        logger.error("claim_promo_task error for %s: %s", user_id, exc)
        return jsonify({"status": "error", "message": "Server error."}), 500


# ============================================================
# ADMIN: PROMO TASK MANAGEMENT (API)
# ============================================================

@app.route("/admin/add_promo_task", methods=["POST"])
def admin_add_promo_task():
    if not check_admin_token(request):
        return jsonify({"status": "error"}), 401
    data        = request.get_json(silent=True) or {}
    task_id     = sanitize_text(data.get("task_id", "")).strip()
    title       = sanitize_text(data.get("title", "")).strip()
    description = sanitize_text(data.get("description", ""), max_length=300).strip()
    link        = sanitize_text(data.get("link", ""), max_length=500).strip()
    try:
        reward = int(data.get("reward", PROMO_TASK_REWARD))
        if reward <= 0:
            reward = PROMO_TASK_REWARD
    except (TypeError, ValueError):
        reward = PROMO_TASK_REWARD

    if not task_id or not title:
        return jsonify({"status": "error", "message": "task_id and title are required."}), 400

    try:
        existing = promo_tasks_col.find_one({"task_id": task_id})
        if existing:
            return jsonify({"status": "error", "message": f"Task '{task_id}' already exists."}), 400
        promo_tasks_col.insert_one({
            "task_id":     task_id,
            "title":       title,
            "description": description,
            "link":        link,
            "reward":      reward,
            "active":      True,
            "created_at":  datetime.utcnow().isoformat(),
        })
        logger.info("Admin added promo task: %s", task_id)
        return jsonify({"status": "success", "message": f"Promo task '{task_id}' added."})
    except Exception as exc:
        logger.error("admin_add_promo_task error: %s", exc)
        return jsonify({"status": "error", "message": "Server error."}), 500


@app.route("/admin/remove_promo_task", methods=["POST"])
def admin_remove_promo_task():
    if not check_admin_token(request):
        return jsonify({"status": "error"}), 401
    data    = request.get_json(silent=True) or {}
    task_id = sanitize_text(data.get("task_id", "")).strip()
    if not task_id:
        return jsonify({"status": "error", "message": "task_id is required."}), 400
    try:
        result = promo_tasks_col.update_one(
            {"task_id": task_id},
            {"$set": {"active": False, "deactivated_at": datetime.utcnow().isoformat()}},
        )
        if result.matched_count:
            return jsonify({"status": "success", "message": f"Promo task '{task_id}' deactivated."})
        return jsonify({"status": "error", "message": "Task not found."}), 404
    except Exception as exc:
        logger.error("admin_remove_promo_task error: %s", exc)
        return jsonify({"status": "error", "message": "Server error."}), 500





# ============================================================
# ₹ RUPEE WALLET — Withdraw & History
# ============================================================

@app.route("/withdraw_rupees", methods=["POST"])
def withdraw_rupees_api():
    """Wrapper: ek user ke liye ek waqt mein sirf ek rupee-withdrawal process hogi."""
    _body = request.get_json(silent=True) or {}
    try:
        _lock_uid = int(_body.get("user_id") or 0)
    except (TypeError, ValueError):
        _lock_uid = 0
    if not _lock_uid:
        return _withdraw_rupees_impl()
    _lock_key = f"wdr_{_lock_uid}"
    if not acquire_db_lock(_lock_key, 30):
        return jsonify({"status": "error", "message": "Aapki request process ho rahi hai. Thoda wait karo."}), 429
    try:
        return _withdraw_rupees_impl()
    finally:
        release_db_lock(_lock_key)


def _withdraw_rupees_impl():
    """User apna rupee balance withdraw kare (UPI ya Google Play)."""
    data = request.get_json(silent=True)
    if not data:
        return jsonify({"status": "error", "message": "No data received."}), 400

    try:
        user_id = int(data.get("user_id", 0))
    except (TypeError, ValueError):
        return jsonify({"status": "error", "message": "Invalid user ID."}), 400

    method_raw      = sanitize_text(data.get("method", "upi")).lower().strip()
    payment_address = sanitize_text(data.get("payment_address", "") or data.get("upi_id", ""), max_length=256)

    METHOD_MAP = {"upi": "upi", "google": "google_redeem", "google_redeem": "google_redeem"}
    method = METHOD_MAP.get(method_raw)
    if not method:
        return jsonify({"status": "error", "message": "Invalid method. Use UPI or Google Play."}), 400

    try:
        amount = round(float(data.get("amount", 0)), 2)
    except (TypeError, ValueError):
        return jsonify({"status": "error", "message": "Invalid amount."}), 400
    if not math.isfinite(amount):
        return jsonify({"status": "error", "message": "Invalid amount."}), 400

    MIN_RUPEE_WITHDRAW = 30.0
    MAX_RUPEE_WITHDRAW = 10000.0

    if amount < MIN_RUPEE_WITHDRAW:
        return jsonify({"status": "error", "message": f"Minimum rupee withdrawal is ₹{MIN_RUPEE_WITHDRAW}."}), 400
    if amount > MAX_RUPEE_WITHDRAW:
        return jsonify({"status": "error", "message": f"Maximum rupee withdrawal is ₹{MAX_RUPEE_WITHDRAW}."}), 400

    if method == "upi":
        upi_pattern = re.compile(r"^[a-zA-Z0-9.\-_]{2,256}@[a-zA-Z]{2,64}$")
        if not payment_address or not upi_pattern.match(payment_address):
            return jsonify({"status": "error", "message": "Invalid UPI ID. Example: name@paytm"}), 400
    elif method == "google_redeem":
        payment_address = "via_telegram"

    if is_rate_limited(f"rupeewd_{user_id}", 10):
        return jsonify({"status": "error", "message": "Please wait before retrying."}), 429

    # ── Referral Check — same logic as coin withdrawal ──────────────────────────
    if get_feature_config().get("referral_active", REFERRAL_ACTIVE):
        _ref_user   = users_col.find_one({"user_id": user_id}, {"referral_count": 1, "_id": 0})
        ref_count   = _ref_user.get("referral_count", 0) if _ref_user else 0
        _ref_needed = PREMIUM_REFERRAL_NEEDED if is_premium(user_id) else 5
        if ref_count < _ref_needed:
            return jsonify({
                "status":  "error",
                "message": f"{_ref_needed - ref_count} aur referral chahiye rupee withdrawal ke liye.",
            }), 400

    # One pending rupee withdrawal at a time
    _pending = rupee_withdrawals_col.find_one({"user_id": user_id, "status": "Pending ⏳"})
    if _pending:
        return jsonify({"status": "error", "message": "Ek withdrawal already pending hai. Approve/reject hone ka wait karo."}), 400

    # Deduct rupees atomically
    result = users_col.find_one_and_update(
        {"user_id": user_id, "rupees": {"$gte": amount}, "blocked": {"$ne": True}},
        {"$inc": {"rupees": -amount}},
        return_document=True,
    )
    if result is None:
        user = users_col.find_one({"user_id": user_id}, {"rupees": 1, "blocked": 1})
        if not user:
            return jsonify({"status": "error", "message": "User not found."}), 404
        if user.get("blocked"):
            return jsonify({"status": "error", "message": "Account blocked."}), 403
        return jsonify({"status": "error", "message": f"Insufficient rupee balance. You have ₹{round(user.get('rupees', 0), 2)}."}), 400

    _invalidate_user_cache(user_id)

    METHOD_LABELS = {"upi": "🏦 UPI", "google_redeem": "🎁 Google Play"}
    method_label = METHOD_LABELS.get(method, method)

    now_utc    = datetime.utcnow()
    IST_OFFSET = timedelta(hours=5, minutes=30)
    now_ist    = now_utc + IST_OFFSET
    withdrawal = {
        "user_id":         user_id,
        "method":          method,
        "payment_address": payment_address,
        "amount":          amount,
        "status":          "Pending ⏳",
        "timestamp":       now_utc,
        "date":            now_ist.strftime("%d %b %Y, %I:%M %p IST"),
        "type":            "rupee",
    }
    try:
        rupee_withdrawals_col.insert_one(withdrawal)
    except Exception as ins_exc:
        # Rupees kat chuke the par request save nahi hui — wapas do
        logger.error("rupee withdraw insert failed for %s, refunding %s: %s", user_id, amount, ins_exc)
        users_col.update_one({"user_id": user_id}, {"$inc": {"rupees": amount}})
        _invalidate_user_cache(user_id)
        return jsonify({"status": "error", "message": "Server error. Aapke rupees safe hain, dobara try karo."}), 500

    addr_display = payment_address if payment_address != "via_telegram" else "Telegram DM"
    tg_username  = md_safe(result.get("username") or "")
    uname_line   = f"Username: @{tg_username}\n" if tg_username else ""

    try:
        bot.send_message(
            ADMIN_ID,
            f"💸 *New Rupee Withdrawal Request*\n\n"
            f"User ID: `{user_id}`\n"
            f"{uname_line}"
            f"Method: {method_label}\n"
            f"Address: `{addr_display}`\n"
            f"Amount: *₹{amount:.2f}*\n"
            f"Remaining Rupees: ₹{round(result.get('rupees', 0), 2)}\n"
            # BUG FIX #3: result return_document=True se post-update doc aata hai
            # matlab rupees already deduct ho chuki hain — dobara amount ghataane
            # ki zaroorat nahi thi, admin ko galat (bahut kam) balance dikh raha tha.
            f"Date: {withdrawal['date']}\n\n"
            f"Approve: `/approverupee {user_id}`\n"
            f"Reject:  `/rejectrupee {user_id}`",
            parse_mode="Markdown",
        )
    except Exception as notify_exc:
        logger.warning("Admin notify failed for rupee withdrawal: %s", notify_exc)

    return jsonify({"status": "success", "message": f"₹{amount:.2f} withdrawal request submitted!"})


@app.route("/get_rupee_history/<int:user_id>", methods=["GET"])
def get_rupee_history_api(user_id: int):
    if is_rate_limited(f"rupee_history_{user_id}", 5):
        return jsonify({"status": "error", "message": "Please wait before refreshing."}), 429
    try:
        history = list(
            rupee_withdrawals_col.find({"user_id": user_id}, {"_id": 0})
            .sort("timestamp", -1)
            .limit(15)
        )
        for h in history:
            if "timestamp" in h and hasattr(h["timestamp"], "isoformat"):
                h["timestamp"] = h["timestamp"].isoformat()
        return jsonify({"status": "success", "data": {"history": history}})
    except Exception as exc:
        logger.error("get_rupee_history error for %s: %s", user_id, exc)
        return jsonify({"status": "error", "message": "Server error."}), 500


# ============================================================
# 💎 VIP TASKS — API endpoints
# ============================================================

@app.route("/get_vip_tasks", methods=["GET"])
def get_vip_tasks_api():
    """Premium users ke liye VIP tasks list + their claimed tasks."""
    try:
        user_id = int(request.args.get("user_id", 0))
    except (TypeError, ValueError):
        return jsonify({"status": "error", "message": "Invalid user ID."}), 400

    if not user_id:
        return jsonify({"status": "error", "message": "user_id required."}), 400

    try:
        # Premium check
        if not is_premium(user_id):
            return jsonify({"status": "error", "message": "Premium membership required."}), 403

        tasks   = list(vip_tasks_col.find({"active": True}, {"_id": 0}))
        user    = users_col.find_one({"user_id": user_id}, {"vip_task_completions": 1, "vip_visits": 1, "_id": 0})
        claimed = (user or {}).get("vip_task_completions", [])
        visited = list(((user or {}).get("vip_visits") or {}).keys())

        return jsonify({"status": "success", "tasks": tasks, "claimed": claimed, "visited": visited})
    except Exception as exc:
        logger.error("get_vip_tasks error for %s: %s", user_id, exc)
        return jsonify({"status": "error", "message": "Server error."}), 500


@app.route("/vip_task_visit", methods=["POST"])
def vip_task_visit_api():
    """User ne VIP task ka link khola — server par time record karo (claim ke liye zaroori)."""
    data = request.get_json(silent=True) or {}
    try:
        user_id = int(data.get("user_id", 0))
    except (TypeError, ValueError):
        return jsonify({"status": "error", "message": "Invalid user ID."}), 400
    task_id = sanitize_text(data.get("task_id", "")).strip()
    if not user_id or not task_id:
        return jsonify({"status": "error", "message": "user_id and task_id required."}), 400
    try:
        if not is_premium(user_id):
            return jsonify({"status": "error", "message": "Premium membership required."}), 403
        if not vip_tasks_col.find_one({"task_id": task_id, "active": True}, {"_id": 1}):
            return jsonify({"status": "error", "message": "VIP task not found."}), 404
        # Pehli visit ka time rakho (baar baar click se timer reset na ho)
        users_col.update_one(
            {"user_id": user_id, f"vip_visits.{task_id}": {"$exists": False}},
            {"$set": {f"vip_visits.{task_id}": datetime.utcnow()}},
        )
        return jsonify({"status": "success"})
    except Exception as exc:
        logger.error("vip_task_visit error for %s: %s", user_id, exc)
        return jsonify({"status": "error", "message": "Server error."}), 500


@app.route("/claim_vip_task", methods=["POST"])
def claim_vip_task_api():
    """VIP task claim karo aur coins receive karo."""
    data = request.get_json(silent=True)
    if not data:
        return jsonify({"status": "error", "message": "No data received."}), 400

    try:
        user_id = int(data.get("user_id", 0))
    except (TypeError, ValueError):
        return jsonify({"status": "error", "message": "Invalid user ID."}), 400

    task_id = sanitize_text(data.get("task_id", "")).strip()
    if not user_id or not task_id:
        return jsonify({"status": "error", "message": "user_id and task_id required."}), 400

    if is_rate_limited(f"vip_task_{user_id}_{task_id}", 15):
        return jsonify({"status": "error", "message": "Please wait before retrying."}), 429

    try:
        # Premium check first — no DB write needed
        if not is_premium(user_id):
            return jsonify({"status": "error", "message": "Premium membership required."}), 403

        # Fetch task — cheap read before atomic write
        task = vip_tasks_col.find_one({"task_id": task_id, "active": True})
        if not task:
            return jsonify({"status": "error", "message": "VIP task not found or no longer active."}), 404

        reward = int(task.get("reward", 20))

        # Link wale task me pehle link khulna zaroori hai (server-side check, min 5 sec pehle)
        if task.get("url"):
            _vu = users_col.find_one({"user_id": user_id}, {"vip_visits": 1, "_id": 0}) or {}
            _vt = (_vu.get("vip_visits") or {}).get(task_id)
            if not _vt:
                return jsonify({"status": "error", "message": "Pehle 'Go to Task' link kholo, phir claim karo."}), 400
            if isinstance(_vt, datetime) and (datetime.utcnow() - _vt).total_seconds() < 5:
                return jsonify({"status": "error", "message": "Thoda ruko, task complete karke claim karo."}), 400

        # Atomic claim: update only if NOT blocked AND task NOT already claimed
        # Prevents double-credit under concurrent requests
        result = users_col.find_one_and_update(
            {
                "user_id":              user_id,
                "blocked":              {"$ne": True},
                "vip_task_completions": {"$ne": task_id},
            },
            {"$inc": {"coins": reward}, "$addToSet": {"vip_task_completions": task_id}},
            projection={"_id": 1},
        )
        if result is None:
            existing = users_col.find_one(
                {"user_id": user_id},
                {"blocked": 1, "vip_task_completions": 1, "_id": 0},
            )
            if not existing:
                return jsonify({"status": "error", "message": "User not found."}), 404
            if existing.get("blocked"):
                return jsonify({"status": "error", "message": "Account blocked."}), 403
            if task_id in existing.get("vip_task_completions", []):
                return jsonify({"status": "error", "message": "You have already claimed this VIP task!"}), 400
            return jsonify({"status": "error", "message": "Server error."}), 500

        _invalidate_user_cache(user_id)
        logger.info("User %s claimed VIP task %s for %s coins", user_id, task_id, reward)
        return jsonify({
            "status":  "success",
            "message": f"💎 +{reward} coins for completing VIP task!",
            "reward":  reward,
        })
    except Exception as exc:
        logger.error("claim_vip_task error for %s: %s", user_id, exc)
        return jsonify({"status": "error", "message": "Server error."}), 500

# ============================================================
# SPONSOR CLICK TRACKING
# ============================================================

@app.route("/click_sponsor", methods=["POST"])
def click_sponsor_api():
    data = request.get_json(silent=True)
    if not data:
        return jsonify({"status": "ok"})
    try:
        user_id = int(data.get("user_id", 0))
    except (TypeError, ValueError):
        return jsonify({"status": "ok"})

    slot_id  = sanitize_text(data.get("slot_id", ""), max_length=20).lower()
    link_url = sanitize_text(data.get("link_url", ""), max_length=500)

    if slot_id not in ("slot1", "slot2", "slot3", "slot4") or not link_url:
        return jsonify({"status": "ok"})
    if is_rate_limited(f"sponsorclick_{user_id}_{slot_id}", 600):
        return jsonify({"status": "ok"})

    try:
        doc = sponsor_clicks_col.find_one({"_id": slot_id})
        if doc is None or doc.get("link_url") != link_url:
            sponsor_clicks_col.replace_one(
                {"_id": slot_id},
                {"_id": slot_id, "link_url": link_url, "count": 1, "users": [user_id]},
                upsert=True,
            )
        else:
            existing_users = doc.get("users", [])
            if user_id not in existing_users:
                sponsor_clicks_col.update_one(
                    {"_id": slot_id},
                    {"$inc": {"count": 1}, "$push": {"users": {"$each": [user_id], "$slice": -3000}}},
                )
        return jsonify({"status": "ok"})
    except Exception as exc:
        logger.error("click_sponsor error: %s", exc)
        return jsonify({"status": "ok"})


# ============================================================
# DEVICE CHECK
# ============================================================

@app.route("/check_device", methods=["POST"])
def check_device_api():
    data = request.get_json(silent=True)
    if not data:
        return jsonify({"status": "ok"})

    try:
        user_id = int(data.get("user_id"))
    except (TypeError, ValueError):
        return jsonify({"status": "ok"})

    ip = request.headers.get("X-Forwarded-For", request.remote_addr)
    if ip:
        ip = ip.split(",")[0].strip()

    fingerprint = sanitize_text(data.get("fingerprint", ""), max_length=128)

    try:
        current_user = users_col.find_one({"user_id": user_id})
        if not current_user:
            return jsonify({"status": "ok"})
        if current_user.get("blocked"):
            return jsonify({"status": "blocked"})

        if fingerprint and not current_user.get("device_exempt"):
            fp_siblings     = list(
                users_col.find(
                    {"fingerprint": fingerprint, "user_id": {"$ne": user_id}, "device_exempt": {"$ne": True}},
                    {"user_id": 1, "joined": 1, "blocked": 1},
                ).limit(50)
            )
            active_siblings = [s for s in fp_siblings if not s.get("blocked")]

            if active_siblings:
                all_accounts = active_siblings + [
                    {"user_id": user_id, "joined": current_user.get("joined"), "blocked": False}
                ]
                all_accounts.sort(key=lambda u: u.get("joined") or "")
                original   = all_accounts[0]
                duplicates = all_accounts[1:]

                banned_ids = []
                for dup in duplicates:
                    dup_id = dup["user_id"]
                    res    = users_col.update_one(
                        {"user_id": dup_id, "blocked": {"$ne": True}},
                        {
                            "$set": {
                                "blocked":      True,
                                "block_reason": "duplicate_device_fingerprint",
                                "blocked_at":   datetime.utcnow().isoformat(),
                                "fp_flagged":   True,
                            }
                        },
                    )
                    if res.modified_count:
                        banned_ids.append(dup_id)
                        logger.warning(
                            "AUTO-BAN: user %s blocked (duplicate fingerprint of %s)",
                            dup_id, original["user_id"],
                        )
                        try:
                            bot.send_message(
                                dup_id,
                                "\U0001f6ab Your account has been blocked.\n"
                                "Reason: Another account from the same device is already registered.\n"
                                "Only one account per device is allowed.",
                            )
                        except Exception:
                            pass

                if banned_ids:
                    try:
                        bot.send_message(
                            ADMIN_ID,
                            "\U0001f6ab *Auto-Ban (Duplicate Device)*\n"
                            f"Original: `{original['user_id']}`\n"
                            f"Banned: {', '.join('`' + str(b) + '`' for b in banned_ids)}",
                            parse_mode="Markdown",
                        )
                    except Exception:
                        pass

                if user_id != original["user_id"]:
                    return jsonify({"status": "blocked"})

        if ip:
            ip_siblings_count = users_col.count_documents(
                {"ip": ip, "user_id": {"$ne": user_id}, "blocked": {"$ne": True}}
            )
            if ip_siblings_count > 0 and not current_user.get("ip_flagged"):
                users_col.update_one({"user_id": user_id}, {"$set": {"ip_flagged": True}})
                try:
                    bot.send_message(
                        ADMIN_ID,
                        f"\u26a0\ufe0f IP Conflict (review only, no auto-ban)\n"
                        f"User `{user_id}` shares IP `{ip}` with {ip_siblings_count} other account(s).",
                        parse_mode="Markdown",
                    )
                except Exception:
                    pass

        update_fields = {}
        if ip:
            update_fields["ip"] = ip
        if fingerprint and not current_user.get("fingerprint"):
            update_fields["fingerprint"] = fingerprint
        if update_fields:
            users_col.update_one({"user_id": user_id}, {"$set": update_fields})

        return jsonify({"status": "ok"})
    except Exception as exc:
        logger.error("check_device error for %s: %s", user_id, exc)
        return jsonify({"status": "ok"})


# ============================================================
# PROMO CODE
# ============================================================

@app.route("/redeem_promo", methods=["POST"])
def redeem_promo_api():
    data = request.get_json(silent=True)
    if not data:
        return jsonify({"status": "error", "message": "No data received."}), 400

    try:
        user_id = int(data.get("user_id"))
    except (TypeError, ValueError):
        return jsonify({"status": "error", "message": "Invalid user ID."}), 400

    code = sanitize_text(data.get("code", "")).upper()
    if not code:
        return jsonify({"status": "error", "message": "Missing promo code."}), 400

    if is_rate_limited(f"promo_{user_id}", 10):
        return jsonify({"status": "error", "message": "Please wait before trying again."}), 429

    user = users_col.find_one({"user_id": user_id}, {"blocked": 1})
    if not user:
        return jsonify({"status": "error", "message": "User not found."}), 404
    if user.get("blocked"):
        return jsonify({"status": "error", "message": "Your account has been blocked."}), 403

    try:
        promo = promos_col.find_one({"code": code})
        if not promo:
            return jsonify({"status": "error", "message": "Invalid promo code."}), 400
        if not promo.get("active", True):
            return jsonify({"status": "error", "message": "This promo code has expired."}), 400

        used_by  = promo.get("used_by", [])
        if user_id in used_by:
            return jsonify({"status": "error", "message": "You have already used this promo code."}), 400

        max_uses = promo.get("max_uses", 0)
        if max_uses > 0 and len(used_by) >= max_uses:
            return jsonify({"status": "error", "message": "This promo code has reached its usage limit."}), 400

        coins = promo.get("coins", 0)
        if coins <= 0:
            return jsonify({"status": "error", "message": "Invalid promo code value."}), 400

        # Atomic claim: used_by + max_uses check aur push ek hi DB operation mein —
        # parallel requests se limit cross ya double-credit nahi hoga.
        _claimed = promos_col.find_one_and_update(
            {
                "code": code,
                "active": {"$ne": False},
                "used_by": {"$ne": user_id},
                "$expr": {"$or": [
                    {"$lte": [{"$ifNull": ["$max_uses", 0]}, 0]},
                    {"$lt": [{"$size": {"$ifNull": ["$used_by", []]}}, "$max_uses"]},
                ]},
            },
            {"$addToSet": {"used_by": user_id}},
        )
        if _claimed is None:
            _p = promos_col.find_one({"code": code}) or {}
            if user_id in (_p.get("used_by") or []):
                return jsonify({"status": "error", "message": "You have already used this promo code."}), 400
            return jsonify({"status": "error", "message": "This promo code has reached its usage limit."}), 400
        try:
            users_col.update_one({"user_id": user_id}, {"$inc": {"coins": coins}})
        except Exception as credit_exc:
            promos_col.update_one({"code": code}, {"$pull": {"used_by": user_id}})   # rollback claim
            raise credit_exc
        _invalidate_user_cache(user_id)
        logger.info("Promo '%s' redeemed by user %s for %s coins.", code, user_id, coins)
        return jsonify({
            "status":  "success",
            "message": f"{coins} coins added to your balance!",
            "data":    {"reward": coins},
        })
    except Exception as exc:
        logger.error("redeem_promo_api error for %s: %s", user_id, exc)
        return jsonify({"status": "error", "message": "Server error. Please try again."}), 500


# ============================================================
# SUPPORT
# ============================================================

@app.route("/send_support", methods=["POST"])
def send_support_api():
    data = request.get_json(silent=True)
    if not data:
        return jsonify({"status": "error", "message": "No data received."}), 400

    try:
        user_id = int(data.get("user_id"))
    except (TypeError, ValueError):
        return jsonify({"status": "error", "message": "Invalid user ID."}), 400

    msg_text = sanitize_text(data.get("message", ""), max_length=1000).strip()
    if not msg_text:
        return jsonify({"status": "error", "message": "Message cannot be empty."}), 400

    allowed, err_msg = check_support_limit(user_id)
    if not allowed:
        return jsonify({"status": "error", "message": err_msg}), 429

    try:
        bot.send_message(
            ADMIN_ID,
            f"\U0001f3a7 *Support Message*\n\nUser ID: `{user_id}`\n\n{msg_text}",
            parse_mode="Markdown",
        )
        users_col.update_one({"user_id": user_id}, {"$inc": {"support_count": 1}})
        return jsonify({"status": "success", "message": "Message sent to admin!"})
    except Exception as exc:
        logger.error("send_support error for %s: %s", user_id, exc)
        return jsonify({"status": "error", "message": "Server error."}), 500


# ============================================================
# ADMIN API ROUTES
# ============================================================

@app.route("/admin/get_users", methods=["GET"])
def admin_get_users():
    if not check_admin_token(request):
        return jsonify({"status": "error"}), 401
    try:
        page  = max(1, int(request.args.get("page", 1)))
        limit = min(50, int(request.args.get("limit", 20)))
    except (ValueError, TypeError):
        page, limit = 1, 20
    skip = (page - 1) * limit
    try:
        total = users_col.count_documents({})
        users = list(
            users_col.find(
                {},
                {"user_id": 1, "username": 1, "coins": 1, "referral_count": 1, "blocked": 1, "joined": 1, "_id": 0},
            ).sort("coins", -1).skip(skip).limit(limit)
        )
        return jsonify({"status": "success", "total": total, "users": users})
    except Exception as exc:
        logger.error("admin_get_users error: %s", exc)
        return jsonify({"status": "error", "message": "Server error"}), 500


@app.route("/admin/get_withdrawals", methods=["GET"])
def admin_get_withdrawals():
    if not check_admin_token(request):
        return jsonify({"status": "error"}), 401
    try:
        status_filter = request.args.get("status", "")
        query         = {"status": status_filter} if status_filter else {}
        withdrawals   = list(
            withdrawals_col.find(query, {"_id": 0}).sort("timestamp", -1).limit(50)
        )
        return jsonify({"status": "success", "withdrawals": withdrawals})
    except Exception as exc:
        logger.error("admin_get_withdrawals error: %s", exc)
        return jsonify({"status": "error", "message": "Server error"}), 500


@app.route("/admin/approve_withdrawal", methods=["POST"])
def admin_approve_withdrawal():
    if not check_admin_token(request):
        return jsonify({"status": "error"}), 401
    data = request.json or {}
    try:
        uid = int(data.get("user_id", 0))
    except (ValueError, TypeError):
        return jsonify({"status": "error", "message": "Invalid user ID"}), 400
    result = withdrawals_col.update_one(
        {"user_id": uid, "status": "Pending \u23f3"},
        {"$set": {"status": "Approved \u2705"}},
    )
    if result.modified_count:
        try:
            bot.send_message(
                uid,
                "\U0001f389 *Your withdrawal has been approved!* Payment is being processed. \u2705",
                parse_mode="Markdown",
            )
        except Exception:
            pass
        return jsonify({"status": "success", "message": f"Withdrawal approved for user {uid}"})
    return jsonify({"status": "error", "message": "No pending withdrawal found"}), 404


@app.route("/admin/reject_withdrawal", methods=["POST"])
def admin_reject_withdrawal():
    if not check_admin_token(request):
        return jsonify({"status": "error"}), 401
    data = request.json or {}
    try:
        uid = int(data.get("user_id", 0))
    except (ValueError, TypeError):
        return jsonify({"status": "error", "message": "Invalid user ID"}), 400
    # BUG FIX: Atomic find_and_update — pehle status update karo, phir amount nikalo
    # Isse double-refund race condition nahi hogi (do requests ek saath nahi kar sakti)
    withdraw = withdrawals_col.find_one_and_update(
        {"user_id": uid, "status": "Pending \u23f3"},
        {"$set": {"status": "Rejected \u274c"}},
        return_document=False,
    )
    if withdraw:
        amount = int(withdraw.get("amount", withdraw.get("coins", 0)))
        users_col.update_one({"user_id": uid}, {"$inc": {"coins": amount}})
        _invalidate_user_cache(uid)
        try:
            bot.send_message(
                uid,
                f"\u274c Your withdrawal was rejected. {amount} coins have been refunded.",
            )
        except Exception:
            pass
        return jsonify({"status": "success", "message": f"Withdrawal rejected, coins refunded to user {uid}"})
    return jsonify({"status": "error", "message": "No pending withdrawal found"}), 404


@app.route("/admin/add_coins", methods=["POST"])
def admin_add_coins():
    if not check_admin_token(request):
        return jsonify({"status": "error"}), 401
    data = request.json or {}
    try:
        uid    = int(data.get("user_id", 0))
        amount = int(data.get("amount", 0))
    except (TypeError, ValueError):
        return jsonify({"status": "error", "message": "Invalid user ID or amount"}), 400
    if amount <= 0:
        return jsonify({"status": "error", "message": "Amount must be positive"}), 400
    _res = users_col.update_one({"user_id": uid}, {"$inc": {"coins": amount}})
    if _res.matched_count == 0:
        return jsonify({"status": "error", "message": "User not found"}), 404
    _invalidate_user_cache(uid)
    try:
        bot.send_message(uid, f"\U0001f381 Admin has gifted you *{amount} coins*!", parse_mode="Markdown")
    except Exception:
        pass
    return jsonify({"status": "success", "message": f"{amount} coins added to user {uid}"})


@app.route("/admin/ban_user", methods=["POST"])
def admin_ban_user():
    if not check_admin_token(request):
        return jsonify({"status": "error"}), 401
    data = request.json or {}
    try:
        uid = int(data.get("user_id", 0))
    except (ValueError, TypeError):
        return jsonify({"status": "error", "message": "Invalid user ID"}), 400
    users_col.update_one({"user_id": uid}, {"$set": {"blocked": True}})
    try:
        bot.send_message(uid, "\u26d4 Your account has been blocked for violating our terms of service.")
    except Exception:
        pass
    logger.info("Admin banned user %s", uid)
    return jsonify({"status": "success", "message": f"User {uid} banned"})


@app.route("/admin/unban_user", methods=["POST"])
def admin_unban_user():
    if not check_admin_token(request):
        return jsonify({"status": "error"}), 401
    data = request.json or {}
    try:
        uid = int(data.get("user_id", 0))
    except (ValueError, TypeError):
        return jsonify({"status": "error", "message": "Invalid user ID"}), 400
    users_col.update_one(
        {"user_id": uid},
        {"$set": {"blocked": False, "fp_flagged": False, "ip_flagged": False}},
    )
    try:
        bot.send_message(uid, "\u2705 Your account has been reinstated. Welcome back!")
    except Exception:
        pass
    logger.info("Admin unbanned user %s", uid)
    return jsonify({"status": "success", "message": f"User {uid} unbanned"})


@app.route("/admin/list_banned", methods=["GET"])
def admin_list_banned():
    if not check_admin_token(request):
        return jsonify({"status": "error"}), 401
    try:
        page = max(1, int(request.args.get("page", 1)))
    except (ValueError, TypeError):
        page = 1
    limit  = 100
    skip   = (page - 1) * limit
    total  = users_col.count_documents({"blocked": True})
    banned = list(
        users_col.find(
            {"blocked": True},
            {"user_id": 1, "username": 1, "coins": 1, "block_reason": 1, "blocked_at": 1,
             "joined": 1, "ip_flagged": 1, "fp_flagged": 1, "_id": 0},
        ).sort("blocked_at", -1).skip(skip).limit(limit)
    )
    return jsonify({"status": "success", "banned_users": banned, "total": total, "page": page})


@app.route("/admin/send_dm", methods=["POST"])
def admin_send_dm():
    if not check_admin_token(request):
        return jsonify({"status": "error"}), 401
    data = request.json or {}
    try:
        uid = int(data.get("user_id", 0))
    except (TypeError, ValueError):
        return jsonify({"status": "error", "message": "Invalid user ID."}), 400
    msg = (data.get("message") or "").strip()
    if not uid or not msg:
        return jsonify({"status": "error", "message": "User ID and message are required."}), 400
    user = users_col.find_one({"user_id": uid}, {"user_id": 1})
    if not user:
        return jsonify({"status": "error", "message": f"User {uid} not registered."}), 404
    try:
        try:
            bot.send_message(uid, msg, parse_mode="Markdown")
        except Exception:
            bot.send_message(uid, msg)
        return jsonify({"status": "success", "message": f"Message sent to user {uid}!"})
    except Exception as exc:
        logger.error("admin_send_dm error for %s: %s", uid, exc)
        return jsonify({"status": "error", "message": "Failed to send message."}), 500


@app.route("/admin/sponsor_clicks", methods=["GET"])
def admin_sponsor_clicks():
    if not check_admin_token(request):
        return jsonify({"status": "error"}), 401
    try:
        docs   = list(sponsor_clicks_col.find({}, {"_id": 1, "link_url": 1, "count": 1}))
        result = {d["_id"]: {"count": d.get("count", 0), "link_url": d.get("link_url", "")} for d in docs}
        return jsonify({"status": "success", "clicks": result})
    except Exception as exc:
        logger.error("admin_sponsor_clicks error: %s", exc)
        return jsonify({"status": "error", "message": "Server error"}), 500


# ============================================================
# SERVER HEALTH
# ============================================================

_SERVER_START_TIME = time.time()


@app.route("/admin/health", methods=["GET"])
def admin_health():
    if not check_admin_token(request):
        return jsonify({"status": "error"}), 401
    try:
        cpu_pct    = psutil.cpu_percent(interval=0.5)
        mem        = psutil.virtual_memory()
        disk       = psutil.disk_usage("/")
        uptime_sec = int(time.time() - _SERVER_START_TIME)
        h, rem     = divmod(uptime_sec, 3600)
        m, s       = divmod(rem, 60)
        return jsonify({
            "status":        "ok",
            "cpu_pct":       cpu_pct,
            "mem_used_mb":   round(mem.used / 1024 / 1024, 1),
            "mem_total_mb":  round(mem.total / 1024 / 1024, 1),
            "mem_pct":       mem.percent,
            "disk_used_gb":  round(disk.used / 1024 / 1024 / 1024, 2),
            "disk_total_gb": round(disk.total / 1024 / 1024 / 1024, 2),
            "disk_pct":      disk.percent,
            "uptime":        f"{h}h {m}m {s}s",
            "uptime_sec":    uptime_sec,
        })
    except Exception as exc:
        logger.error("admin_health error: %s", exc)
        return jsonify({"status": "error", "message": str(exc)}), 500


def _do_broadcast(msg: str) -> None:
    user_ids = [u["user_id"] for u in users_col.find({}, {"user_id": 1})]
    sent = failed = 0
    for uid in user_ids:
        try:
            bot.send_message(uid, msg, parse_mode="Markdown")
            sent += 1
        except Exception:
            failed += 1
        time.sleep(0.05)
    logger.info("Broadcast complete: %s sent, %s failed", sent, failed)


def _do_broadcast_photo(photo_url: str, caption: str) -> None:
    """Sabhi users ko ek image + caption bhejo."""
    user_ids = [u["user_id"] for u in users_col.find({}, {"user_id": 1})]
    sent = failed = 0
    for uid in user_ids:
        try:
            bot.send_photo(uid, photo_url, caption=caption, parse_mode="Markdown")
            sent += 1
        except Exception:
            failed += 1
        time.sleep(0.05)
    logger.info("Photo broadcast complete: %s sent, %s failed", sent, failed)


@app.route("/admin/broadcast", methods=["POST"])
def admin_broadcast():
    if not check_admin_token(request):
        return jsonify({"status": "error"}), 401
    data = request.json or {}
    msg  = (data.get("message") or "").strip()
    if not msg:
        return jsonify({"status": "error", "message": "Empty message"}), 400
    total = users_col.count_documents({})
    Thread(target=_do_broadcast, args=(msg,), daemon=True).start()
    return jsonify({"status": "success", "message": f"Broadcast started for ~{total} users."})


# ============================================================
# ADMIN PANEL ENDPOINTS
# ============================================================

@app.route("/admin/login", methods=["POST"])
def admin_login():
    ip        = _get_client_ip()
    data      = request.json or {}
    submitted = (data.get("token") or "").strip()

    if not ADMIN_TOKEN:
        return jsonify({"status": "error", "message": "ADMIN_TOKEN not configured on server"}), 500

    # Lockout check karo pehle — bina counter increment kiye (BUG FIX: pehle success=False se double increment hota tha)
    locked, secs_left = _is_admin_locked(ip)
    if locked:
        mins = secs_left // 60
        secs = secs_left % 60
        logger.warning("SECURITY: Admin login blocked for IP %s (lockout %dm %ds remaining).", ip, mins, secs)
        try:
            bot.send_message(
                ADMIN_ID,
                f"\U0001f6a8 *Admin Login Lockout Active*\n\n"
                f"\U0001f310 IP: `{ip}`\n"
                f"\u23f3 Lockout remaining: `{mins}m {secs}s`\n\n"
                f"_Someone is repeatedly trying to access admin panel from this IP._",
                parse_mode="Markdown",
            )
        except Exception:
            pass
        return jsonify({
            "status":  "error",
            "message": f"Too many failed attempts. Try again in {mins}m {secs}s.",
        }), 429

    if submitted and hmac.compare_digest(submitted, ADMIN_TOKEN):
        check_admin_login_attempt(ip, success=True)
        logger.info("Admin login success from IP %s", ip)
        return jsonify({"status": "success", "message": "Authenticated"})

    # Wrong token — ek baar increment karo (pehle yahan aur upar dono baar hota tha)
    _, remaining = check_admin_login_attempt(ip, success=False)
    logger.warning("SECURITY: Admin login failed from IP %s (%d attempts remaining).", ip, remaining)
    if remaining <= 2:
        try:
            bot.send_message(
                ADMIN_ID,
                f"\u26a0\ufe0f *Admin Login Alert*\n\n"
                f"\U0001f310 IP: `{ip}`\n"
                f"\u274c Wrong token entered\n"
                f"\U0001f512 Attempts remaining before lockout: `{remaining}`",
                parse_mode="Markdown",
            )
        except Exception:
            pass
    return jsonify({
        "status":  "error",
        "message": f"Invalid token. {remaining} attempt(s) remaining before lockout.",
    }), 401


@app.route("/admin/get_config", methods=["GET"])
def admin_get_config():
    if not check_admin_token(request):
        return jsonify({"status": "error"}), 401
    try:
        codes  = get_live_task_codes() or {}
        merged = {**TASK_CODES, **codes}
        return jsonify({"status": "success", "task_codes": merged})
    except Exception as exc:
        logger.error("admin_get_config error: %s", exc)
        return jsonify({"status": "error", "message": "Server error"}), 500


@app.route("/admin/update_codes", methods=["POST"])
def admin_update_codes():
    if not check_admin_token(request):
        return jsonify({"status": "error"}), 401
    data     = request.json or {}
    codes_in = data.get("codes") or {}
    notify   = bool(data.get("notify", False))

    if not isinstance(codes_in, dict) or not codes_in:
        return jsonify({"status": "error", "message": "No codes provided"}), 400

    accepted = {}
    rejected = []
    for k, v in codes_in.items():
        if k not in TASK_CODES:
            rejected.append(k)
            continue
        v_clean = str(v or "").strip().upper()
        if not re.match(r"^[A-Z0-9_]{2,30}$", v_clean):
            rejected.append(k)
            continue
        accepted[k] = v_clean

    if not accepted:
        return jsonify({
            "status":  "error",
            "message": f"No valid codes. Rejected: {', '.join(rejected) or 'all'}",
        }), 400

    try:
        for k, v in accepted.items():
            TASK_CODES[k] = v
        merged = {**TASK_CODES}
        config_col.update_one(
            {"_id": "task_codes"},
            {"$set": {"codes": merged, "updated_at": datetime.utcnow().isoformat()}},
            upsert=True,
        )
        global _task_codes_cache, _task_codes_cache_time
        _task_codes_cache      = None
        _task_codes_cache_time = 0.0

        logger.info("Admin panel updated codes: %s (notify=%s)", list(accepted.keys()), notify)

        if notify:
            lines = ["\U0001f504 *Task Codes Updated!*\n"]
            for k, v in accepted.items():
                display = TASK_DISPLAY_NAMES.get(k, k.upper())
                lines.append(f"\u2022 {display}: `{v}`")
            lines.append("\nOpen the Mini App and use the new codes to earn coins! \U0001fa99")
            notice = "\n".join(lines)
            _spawn_broadcast(
                notice,
                admin_chat_id=ADMIN_ID,
                summary_label=f"Codes updated: {', '.join(accepted.keys())}",
            )

        return jsonify({
            "status":  "success",
            "message": f"{len(accepted)} code(s) updated" + (", broadcasting\u2026" if notify else " (silent)"),
            "updated": accepted,
            "rejected": rejected,
        })
    except Exception as exc:
        logger.error("admin_update_codes error: %s", exc)
        return jsonify({"status": "error", "message": "Server error"}), 500


@app.route("/admin/withdrawals", methods=["GET"])
def admin_withdrawals_panel():
    if not check_admin_token(request):
        return jsonify({"status": "error"}), 401
    try:
        status_arg = (request.args.get("status") or "pending").lower()
        if status_arg == "all":
            query = {}
        elif status_arg == "approved":
            query = {"status": "Approved \u2705"}
        elif status_arg == "rejected":
            query = {"status": "Rejected \u274c"}
        else:
            query = {"status": "Pending \u23f3"}

        rows = list(withdrawals_col.find(query, {"_id": 0}).sort("date", -1).limit(100))
        for w in rows:
            if "amount" in w and "coins" not in w:
                w["coins"] = w["amount"]
        return jsonify({"status": "success", "withdrawals": rows})
    except Exception as exc:
        logger.error("admin_withdrawals_panel error: %s", exc)
        return jsonify({"status": "error", "message": "Server error"}), 500


@app.route("/admin/update_withdrawal", methods=["POST"])
def admin_update_withdrawal():
    if not check_admin_token(request):
        return jsonify({"status": "error"}), 401
    data = request.json or {}
    try:
        uid = int(data.get("user_id", 0))
    except (ValueError, TypeError):
        return jsonify({"status": "error", "message": "Invalid user ID"}), 400
    action = (data.get("action") or "").strip().lower()
    if action not in {"approve", "reject"}:
        return jsonify({"status": "error", "message": "Action must be 'approve' or 'reject'"}), 400

    pending_status = "Pending \u23f3"

    try:
        # Atomic: status pehle badlo — double click / do admin ek saath ho to sirf ek jeetega
        withdraw = withdrawals_col.find_one_and_update(
            {"user_id": uid, "status": pending_status},
            {"$set": {"status": "Approved \u2705" if action == "approve" else "Rejected \u274c"}},
            return_document=False,
        )
        if not withdraw:
            return jsonify({"status": "error", "message": "No pending withdrawal found"}), 404

        if action == "approve":
            try:
                bot.send_message(
                    uid,
                    "\U0001f389 *Your withdrawal has been approved!* Payment is being processed. \u2705",
                    parse_mode="Markdown",
                )
            except Exception:
                pass
            logger.info("Admin panel approved withdrawal for %s", uid)
            return jsonify({"status": "success", "message": f"Withdrawal approved for user {uid}"})

        amount = int(withdraw.get("amount", withdraw.get("coins", 0)))
        users_col.update_one({"user_id": uid}, {"$inc": {"coins": amount}})
        _invalidate_user_cache(uid)
        try:
            bot.send_message(
                uid,
                f"\u274c Your withdrawal was rejected. {amount} coins have been refunded to your balance.",
            )
        except Exception:
            pass
        logger.info("Admin panel rejected withdrawal for %s (refund %s)", uid, amount)
        return jsonify({"status": "success", "message": f"Withdrawal rejected, {amount} coins refunded"})
    except Exception as exc:
        logger.error("admin_update_withdrawal error: %s", exc)
        return jsonify({"status": "error", "message": "Server error"}), 500


@app.route("/admin/stats", methods=["GET"])
def admin_stats():
    if not check_admin_token(request):
        return jsonify({"status": "error"}), 401
    try:
        total_users = users_col.count_documents({})
        pending     = withdrawals_col.count_documents({"status": "Pending \u23f3"})
        approved    = withdrawals_col.count_documents({"status": "Approved \u2705"})
        agg         = list(users_col.aggregate([
            {"$group": {"_id": None, "total": {"$sum": {"$ifNull": ["$coins", 0]}}}}
        ]))
        total_coins = int(agg[0]["total"]) if agg else 0
        return jsonify({
            "status":       "success",
            "total_users":  total_users,
            "pending":      pending,
            "approved":     approved,
            "total_coins":  total_coins,
        })
    except Exception as exc:
        logger.error("admin_stats error: %s", exc)
        return jsonify({"status": "error", "message": "Server error"}), 500


@app.route("/admin/search_user", methods=["GET"])
def admin_search_user():
    if not check_admin_token(request):
        return jsonify({"status": "error"}), 401
    user_id_raw  = (request.args.get("user_id")  or "").strip()
    username_raw = (request.args.get("username") or "").strip().lstrip("@")
    query = {}
    if user_id_raw:
        try:
            query = {"user_id": int(user_id_raw)}
        except (ValueError, TypeError):
            return jsonify({"status": "error", "message": "Invalid user ID"}), 400
    elif username_raw:
        query = {"username": {"$regex": f"^{re.escape(username_raw)}$", "$options": "i"}}
    else:
        return jsonify({"status": "error", "message": "User ID or username is required"}), 400

    user = users_col.find_one(
        query,
        {
            "_id": 0, "user_id": 1, "username": 1, "coins": 1, "referrals": 1,
            "referral_count": 1, "blocked": 1, "joined": 1, "joined_at": 1,
            "ip_flagged": 1, "fp_flagged": 1, "task_completions": 1,
            "promo_task_completions": 1, "channel_claims": 1,
            "ads_today": 1, "ads_date": 1,
        },
    )
    if not user:
        return jsonify({"status": "error", "message": "User not found"}), 404

    referrals      = get_referral_list(int(user["user_id"]))
    referred_users = [r for r in referrals.split(",") if r.strip()]
    if "joined" not in user:
        user["joined"] = user.get("joined_at", "\u2014")
    user["referral_count"] = user.get("referral_count", len(referred_users))
    user["referrals"]      = referrals
    user["referrals_made"] = len(referred_users)
    return jsonify({"status": "success", "user": user})


# ============================================================
# LOTTERY HELPERS + USER ENDPOINTS
# ============================================================

def get_lottery_config() -> dict:
    global _lottery_cfg_cache, _lottery_cfg_cache_time
    now = time.time()
    if _lottery_cfg_cache is not None and now - _lottery_cfg_cache_time < LOTTERY_CFG_CACHE_TTL:
        return _lottery_cfg_cache
    try:
        cfg    = config_col.find_one({"_id": "lottery_config"}) or {}
        merged = {
            "ticket_price": int(cfg.get("ticket_price", LOTTERY_DEFAULTS["ticket_price"])),
            "prize":        int(cfg.get("prize",        LOTTERY_DEFAULTS["prize"])),
            "active":       bool(cfg.get("active",      LOTTERY_DEFAULTS["active"])),
        }
    except Exception:
        merged = dict(LOTTERY_DEFAULTS)
    _lottery_cfg_cache      = merged
    _lottery_cfg_cache_time = now
    return merged


def _bust_lottery_cache():
    global _lottery_cfg_cache, _lottery_cfg_cache_time
    _lottery_cfg_cache      = None
    _lottery_cfg_cache_time = 0.0


def _today_round_id() -> str:
    return f"round_{date.today().isoformat()}"


def _get_or_create_today_round() -> dict:
    rid = _today_round_id()
    cfg = get_lottery_config()
    round_doc = lottery_col.find_one_and_update(
        {"_id": rid},
        {"$setOnInsert": {
            "ticket_price": cfg["ticket_price"],
            "prize":        cfg["prize"],
            "participants": [],
            "winner":       None,
            "drawn":        False,
            "created_at":   datetime.utcnow().isoformat(),
        }},
        upsert=True,
        return_document=True,
    )
    return round_doc or lottery_col.find_one({"_id": rid})


def _perform_auto_draw(rid: str, notify_chat_id: int | None = None) -> dict:
    """
    Core lottery draw logic — reusable by both manual /drawlottery and
    (auto-draw thread hata diya gaya — draw sirf /drawlottery se hota hai).
    """
    rdoc = lottery_col.find_one({"_id": rid})
    if not rdoc:
        return {"success": False, "message": "No lottery round found for today (no tickets sold yet)."}
    if rdoc.get("drawn"):
        winner = rdoc.get("winner", "?")
        return {"success": False, "message": f"Round already drawn. Winner: {winner}"}

    participants = rdoc.get("participants", [])
    if not participants:
        return {"success": False, "message": "No participants in today's round. Draw skipped."}

    prize     = int(rdoc.get("prize", LOTTERY_DEFAULTS["prize"]))
    winner_id = secrets.choice(participants)

    locked = lottery_col.find_one_and_update(
        {"_id": rid, "drawn": False},
        {"$set": {"drawn": True, "winner": winner_id, "drawn_at": datetime.utcnow().isoformat()}},
        return_document=True,
    )
    if not locked:
        return {"success": False, "message": "Round was just drawn by another process."}

    users_col.update_one(
        {"user_id": winner_id},
        {
            "$inc": {"coins": prize},
            "$set": {
                "pending_winner_popup": True,
                "pending_winner_prize": prize,
            },
        },
    )
    logger.info("Lottery drawn: round=%s winner=%s prize=%s", rid, winner_id, prize)

    def _notify():
        try:
            bot.send_message(
                winner_id,
                f"\U0001f389 *CONGRATULATIONS!* \U0001f389\n\n"
                f"You won today's lottery!\n\n"
                f"\U0001f3c6 Prize: *{prize}* \U0001fa99 has been added to your balance!\n"
                f"\U0001f3b0 Round: `{rid}`\n\n"
                f"Open the Mini App to check your new balance \U0001f680",
                parse_mode="Markdown",
            )
        except Exception as exc:
            logger.warning("Notify winner %s failed: %s", winner_id, exc)

        losers = [uid for uid in participants if uid != winner_id]
        for uid in losers:
            try:
                bot.send_message(
                    uid,
                    f"\U0001f3b0 *Today's Lottery Result*\n\n"
                    f"Winner: `{winner_id}` (won {prize} \U0001fa99)\n"
                    f"Total tickets: {len(participants)}\n\n"
                    f"Better luck next time! \U0001f340\n"
                    f"_New round opens at 00:00 UTC._",
                    parse_mode="Markdown",
                )
                time.sleep(0.05)
            except Exception:
                pass

        if LOTTERY_CHANNEL:
            try:
                bot.send_message(
                    LOTTERY_CHANNEL,
                    f"\U0001f3b0 *Daily Lottery Result \u2014 {rid}*\n\n"
                    f"\U0001f3c6 Winner: `{winner_id}`\n"
                    f"\U0001f4b0 Prize: *{prize}* \U0001fa99\n"
                    f"\U0001f465 Total tickets: {len(participants)}\n\n"
                    f"Congratulations to the winner! \U0001f389\n"
                    f"_New round starts at 00:00 UTC. Buy your ticket in the bot!_",
                    parse_mode="Markdown",
                )
            except Exception as exc:
                logger.warning("Lottery channel announce failed: %s", exc)

        if notify_chat_id:
            try:
                bot.send_message(
                    notify_chat_id,
                    f"\u2705 Lottery notifications sent to {len(losers)} loser(s) + 1 winner.",
                )
            except Exception:
                pass

    threading.Thread(target=_notify, daemon=True, name=f"lottery-notify-{rid}").start()

    return {
        "success":      True,
        "message":      f"Draw complete! Winner: {winner_id}, Prize: {prize} \U0001fa99",
        "winner_id":    winner_id,
        "prize":        prize,
        "participants": len(participants),
    }


@app.route("/admin/lottery", methods=["GET"])
def admin_lottery_status():
    if not check_admin_token(request):
        return jsonify({"status": "error"}), 401
    try:
        cfg          = get_lottery_config()
        round_doc    = lottery_col.find_one({"_id": _today_round_id()}, {"_id": 0}) or {}
        participants = round_doc.get("participants", [])
        return jsonify({
            "status": "success",
            "config": cfg,
            "today": {
                "round_id":     _today_round_id(),
                "ticket_price": round_doc.get("ticket_price", cfg["ticket_price"]),
                "prize":        round_doc.get("prize", cfg["prize"]),
                "tickets_sold": len(participants),
                "pool_coins":   len(participants) * round_doc.get("ticket_price", cfg["ticket_price"]),
                "drawn":        round_doc.get("drawn", False),
                "winner":       round_doc.get("winner"),
            },
        })
    except Exception as exc:
        logger.error("admin_lottery_status error: %s", exc)
        return jsonify({"status": "error", "message": "Server error"}), 500


@app.route("/get_lottery_status", methods=["GET"])
def get_lottery_status():
    try:
        user_id = int(request.args.get("user_id", 0))
    except (ValueError, TypeError):
        user_id = 0

    cfg       = get_lottery_config()
    round_doc = _get_or_create_today_round()
    participants = round_doc.get("participants", [])

    last_drawn = lottery_col.find_one(
        {"drawn": True, "winner": {"$ne": None}},
        sort=[("drawn_at", -1)],
        projection={"_id": 1, "winner": 1, "prize": 1, "drawn_at": 1},
    ) or {}

    return jsonify({
        "status":       "success",
        "active":       cfg["active"],
        "ticket_price": round_doc.get("ticket_price", cfg["ticket_price"]),
        "prize":        round_doc.get("prize", cfg["prize"]),
        "tickets_sold": len(participants),
        "has_ticket":   user_id in participants if user_id else False,
        "drawn":        round_doc.get("drawn", False),
        "round_id":     round_doc.get("_id"),
        "last_winner":  {
            "user_id":  last_drawn.get("winner"),
            "prize":    last_drawn.get("prize"),
            "round_id": last_drawn.get("_id"),
        } if last_drawn else None,
    })


@app.route("/buy_lottery_ticket", methods=["POST"])
def buy_lottery_ticket():
    data = request.json or {}
    try:
        user_id = int(data.get("user_id", 0))
    except (ValueError, TypeError):
        return jsonify({"status": "error", "message": "Invalid user ID."}), 400
    if not user_id:
        return jsonify({"status": "error", "message": "User ID required."}), 400
    if is_rate_limited(f"lottery_{user_id}", 10):
        return jsonify({"status": "error", "message": "Please wait before buying another ticket."}), 429

    cfg = get_lottery_config()
    if not cfg["active"]:
        return jsonify({"status": "error", "message": "Lottery is currently disabled."}), 400

    round_doc = _get_or_create_today_round()
    if round_doc.get("drawn"):
        return jsonify({"status": "error", "message": "Today's round already drawn. Try tomorrow!"}), 400

    ticket_price = int(round_doc.get("ticket_price", cfg["ticket_price"]))
    rid          = round_doc["_id"]

    if user_id in round_doc.get("participants", []):
        return jsonify({"status": "error", "message": "You already have a ticket for today!"}), 400

    user = users_col.find_one_and_update(
        {"user_id": user_id, "coins": {"$gte": ticket_price}, "blocked": {"$ne": True}},
        {"$inc": {"coins": -ticket_price}},
        return_document=True,
    )
    if not user:
        u = users_col.find_one({"user_id": user_id}, {"coins": 1, "blocked": 1, "_id": 0})
        if not u:
            return jsonify({"status": "error", "message": "User not found."}), 404
        if u.get("blocked"):
            return jsonify({"status": "error", "message": "Your account is blocked."}), 403
        return jsonify({
            "status":  "error",
            "message": f"Need {ticket_price} coins. You have {u.get('coins', 0)}.",
        }), 400

    add_result = lottery_col.update_one(
        {"_id": rid, "participants": {"$ne": user_id}, "drawn": False},
        {"$addToSet": {"participants": user_id}},
    )
    if add_result.modified_count != 1:
        users_col.update_one({"user_id": user_id}, {"$inc": {"coins": ticket_price}})
        return jsonify({"status": "error", "message": "Could not buy ticket. Please try again."}), 409

    new_balance = int(user.get("coins", 0))
    refreshed   = lottery_col.find_one({"_id": rid}, {"participants": 1, "_id": 0}) or {}
    return jsonify({
        "status":       "success",
        "message":      "\U0001f3ab Ticket purchased! Good luck \U0001f340",
        "new_balance":  new_balance,
        "tickets_sold": len(refreshed.get("participants", [])),
    })


# ============================================================
# SPIN WHEEL + COIN MINING API ENDPOINTS
# ============================================================

# ── Feature Config (frontend ke liye) ────────────────────────

@app.route("/get_feature_config", methods=["GET"])
def get_feature_config_api():
    """Frontend is se puchta hai ki spin/mining lock hai ya nahi."""
    cfg = get_feature_config()
    return jsonify({"status": "success", **cfg})


# ══════════════════════════════════════════════════
#  🎡 SPIN WHEEL
# ══════════════════════════════════════════════════

@app.route("/spin_token/<int:user_id>", methods=["POST"])
def spin_token_api(user_id: int):
    """
    Step 1: Frontend pehle yeh call kare — ad dikhane se pehle.
    Token milega, jisko /do_spin mein use karo.
    """
    if user_id <= 0:
        return jsonify({"status": "error", "message": "Invalid user ID."}), 400

    cfg = get_feature_config()
    if not cfg.get("spin_active"):
        return jsonify({"status": "locked", "message": "Spin Wheel is currently locked by admin."}), 403

    if is_rate_limited(f"spintoken_{user_id}", 15):
        return jsonify({"status": "error", "message": "Please wait before requesting another spin."}), 429

    try:
        user = users_col.find_one({"user_id": user_id}, {"blocked": 1, "spins_today": 1, "spins_date": 1})
        if not user:
            return jsonify({"status": "error", "message": "User not found."}), 404
        if user.get("blocked"):
            return jsonify({"status": "error", "message": "Your account has been blocked."}), 403

        today     = str(date.today())
        spins_date = user.get("spins_date", "")
        spins_done = user.get("spins_today", 0) if spins_date == today else 0

        _tok_limit = PREMIUM_SPIN_PER_DAY if is_premium(user_id) else SPIN_PER_DAY
        if spins_done >= _tok_limit:
            return jsonify({
                "status":  "error",
                "message": f"Daily spin limit reached ({_tok_limit}/{_tok_limit}). Come back tomorrow!",
                "data":    {"spins_done": spins_done, "spins_total": _tok_limit},
            }), 400

        # Stale tokens saaf karo
        ad_reward_tokens_col.delete_many({"user_id": user_id, "source": "spin_wheel"})

        raw_token  = secrets.token_urlsafe(32)
        token_hash = hashlib.sha256(raw_token.encode()).hexdigest()
        expires_at = datetime.utcnow() + timedelta(seconds=SPIN_TOKEN_TTL)

        ad_reward_tokens_col.insert_one({
            "_id":        token_hash,
            "user_id":    user_id,
            "source":     "spin_wheel",
            "created_at": datetime.utcnow(),
            "expires_at": expires_at,
        })

        return jsonify({
            "status":      "success",
            "token":       raw_token,
            "expires_in":  SPIN_TOKEN_TTL,
            "spins_done":  spins_done,
            "spins_total": _tok_limit,
        })
    except Exception as exc:
        logger.error("spin_token_api error for %s: %s", user_id, exc)
        return jsonify({"status": "error", "message": "Server error."}), 500


@app.route("/do_spin/<int:user_id>", methods=["POST"])
def do_spin_api(user_id: int):
    """
    Step 2: Ad dekhne ke baad yahan token bhejo — spin result milega.
    """
    if user_id <= 0:
        return jsonify({"status": "error", "message": "Invalid user ID."}), 400

    cfg = get_feature_config()
    if not cfg.get("spin_active"):
        return jsonify({"status": "locked", "message": "Spin Wheel is currently locked by admin."}), 403

    if is_rate_limited(f"dospin_{user_id}", 10):
        return jsonify({"status": "error", "message": "Please wait before spinning again."}), 429

    data      = request.get_json(silent=True) or {}
    raw_token = (data.get("token") or "").strip()
    if not raw_token:
        return jsonify({"status": "error", "message": "Spin token missing. Watch the ad first."}), 400

    try:
        token_hash = hashlib.sha256(raw_token.encode()).hexdigest()
        token_doc  = ad_reward_tokens_col.find_one_and_delete({
            "_id":     token_hash,
            "user_id": user_id,
            "source":  "spin_wheel",
        })
        if not token_doc:
            return jsonify({"status": "error", "message": "Invalid or already used spin token."}), 403
        if token_doc.get("expires_at") and token_doc["expires_at"] < datetime.utcnow():
            return jsonify({"status": "error", "message": "Spin token expired. Watch the ad again."}), 403

        user = users_col.find_one({"user_id": user_id})
        if not user:
            return jsonify({"status": "error", "message": "User not found."}), 404
        if user.get("blocked"):
            return jsonify({"status": "error", "message": "Your account has been blocked."}), 403

        today      = str(date.today())
        spins_date = user.get("spins_date", "")
        spins_done = user.get("spins_today", 0) if spins_date == today else 0

        _spin_limit = PREMIUM_SPIN_PER_DAY if is_premium(user_id) else SPIN_PER_DAY
        if spins_done >= _spin_limit:
            return jsonify({
                "status":  "error",
                "message": f"Daily spin limit reached ({_spin_limit}/{_spin_limit}). Come back tomorrow!",
            }), 400

        # Atomic spin-slot claim: parallel requests daily limit paar nahi kar sakti
        slot = users_col.update_one(
            {"user_id": user_id, "spins_date": today, "spins_today": {"$lt": _spin_limit}},
            {"$inc": {"spins_today": 1}},
        )
        if slot.modified_count == 0:
            slot = users_col.update_one(
                {"user_id": user_id, "spins_date": {"$ne": today}},
                {"$set": {"spins_today": 1, "spins_date": today}},
            )
        if slot.modified_count == 0:
            return jsonify({
                "status":  "error",
                "message": f"Daily spin limit reached ({_spin_limit}/{_spin_limit}). Come back tomorrow!",
            }), 400
        fresh = users_col.find_one({"user_id": user_id}, {"spins_today": 1}) or {}
        new_spins = int(fresh.get("spins_today", spins_done + 1))

        # Weighted random spin result
        reward = random.choices(SPIN_REWARDS, weights=SPIN_WEIGHTS, k=1)[0]
        if reward > 0:
            users_col.update_one({"user_id": user_id}, {"$inc": {"coins": reward}})
        _invalidate_user_cache(user_id)
        logger.info("User %s spun: reward=%s spins=%s/%s", user_id, reward, new_spins, _spin_limit)
        # Referral commission — non-blocking, 10% to sponsor (only if won)
        if reward > 0:
            _fire_commission(user_id, reward, "game", f"spin_{user_id}_{today}_{new_spins}")

        if reward == 0:
            msg = "Better luck next time! \U0001f340"
        elif reward >= 50:
            msg = f"\U0001f389 JACKPOT! You won *{reward} coins*!"
        else:
            msg = f"You won *{reward} coins*! \U0001fa99"

        return jsonify({
            "status":      "success",
            "reward":      reward,
            "message":     msg,
            "spins_done":  new_spins,
            "spins_total": _spin_limit,
            "spins_left":  _spin_limit - new_spins,
        })
    except Exception as exc:
        logger.error("do_spin_api error for %s: %s", user_id, exc)
        return jsonify({"status": "error", "message": "Server error."}), 500


@app.route("/get_spin_status/<int:user_id>", methods=["GET"])
def get_spin_status_api(user_id: int):
    """Frontend ke liye spin status — kitne spins bache hain."""
    cfg = get_feature_config()
    try:
        user = users_col.find_one({"user_id": user_id}, {"spins_today": 1, "spins_date": 1})
        if not user:
            return jsonify({"status": "error", "message": "User not found."}), 404
        today      = str(date.today())
        spins_date = user.get("spins_date", "")
        spins_done = user.get("spins_today", 0) if spins_date == today else 0
        return jsonify({
            "status":       "success",
            "spin_active":  cfg.get("spin_active", True),
            "spins_done":   spins_done,
            "spins_total":  PREMIUM_SPIN_PER_DAY if is_premium(user_id) else SPIN_PER_DAY,
            "spins_left":   max(0, (PREMIUM_SPIN_PER_DAY if is_premium(user_id) else SPIN_PER_DAY) - spins_done),
            "ad_required":  SPIN_AD_REQUIRED,
        })
    except Exception as exc:
        logger.error("get_spin_status error for %s: %s", user_id, exc)
        return jsonify({"status": "error", "message": "Server error."}), 500


# ══════════════════════════════════════════════════
#  ⛏️ COIN MINING
# ══════════════════════════════════════════════════

@app.route("/mining_ad_token/<int:user_id>", methods=["POST"])
def mining_ad_token_api(user_id: int):
    """
    Step 1: Mining shuru karne se pehle 2 ads dekhne hote hain.
    Har ad ke liye ek token generate hota hai.
    """
    if user_id <= 0:
        return jsonify({"status": "error", "message": "Invalid user ID."}), 400

    cfg = get_feature_config()
    if not cfg.get("mining_active"):
        return jsonify({"status": "locked", "message": "Coin Mining is currently locked by admin."}), 403

    if is_rate_limited(f"miningtoken_{user_id}", 15):
        return jsonify({"status": "error", "message": "Please wait before requesting another mining token."}), 429

    try:
        user = users_col.find_one(
            {"user_id": user_id},
            {"blocked": 1, "mining_start_time": 1, "mining_ads_count": 1,
             "mining_ads_date": 1, "last_mining_collect": 1,
             "mining_level": 1}   # BUG FIX A: ye field projection mein nahi thi
        )                          # is wajah se level 3 upgrade ke baad bhi hamesha 1 return hota tha
        if not user:
            return jsonify({"status": "error", "message": "User not found."}), 404
        if user.get("blocked"):
            return jsonify({"status": "error", "message": "Your account has been blocked."}), 403

        # Mining cooldown check — 1 ghanta baad hi fir mine kar sakte ho
        last_collect_str = user.get("last_mining_collect", "")
        if last_collect_str:
            try:
                last_collect_dt = datetime.fromisoformat(last_collect_str)
                elapsed         = (datetime.utcnow() - last_collect_dt).total_seconds()
                cooldown_sec    = MINING_COOLDOWN_SECS
                if elapsed < cooldown_sec:
                    remaining  = int(cooldown_sec - elapsed)
                    mins       = remaining // 60
                    secs       = remaining % 60
                    return jsonify({
                        "status":  "cooldown",
                        "message": f"Mining cooldown active. Wait {mins}m {secs}s.",
                        "data":    {"remaining_seconds": remaining},
                    }), 400
            except ValueError:
                pass

        # Check active mining session nahi hai
        mining_start_str = user.get("mining_start_time", "")
        if mining_start_str:
            try:
                mining_start_dt = datetime.fromisoformat(mining_start_str)
                elapsed         = (datetime.utcnow() - mining_start_dt).total_seconds()
                if elapsed < MINING_DURATION_HOURS * 3600:
                    remaining  = int(MINING_DURATION_HOURS * 3600 - elapsed)
                    mins       = remaining // 60
                    secs       = remaining % 60
                    return jsonify({
                        "status":  "mining",
                        "message": f"Mining already in progress! Collect in {mins}m {secs}s.",
                        "data":    {"remaining_seconds": remaining},
                    }), 400
            except ValueError:
                pass

        # Today ke ads count
        today    = str(date.today())
        ads_date = user.get("mining_ads_date", "")
        ads_done = user.get("mining_ads_count", 0) if ads_date == today else 0

        if ads_done >= MINING_ADS_REQUIRED:
            return jsonify({
                "status":  "error",
                "message": "Already watched all required ads. Start mining now!",
                "data":    {"ads_done": ads_done, "ads_required": MINING_ADS_REQUIRED},
            }), 400

        raw_token  = secrets.token_urlsafe(32)
        token_hash = hashlib.sha256(raw_token.encode()).hexdigest()
        expires_at = datetime.utcnow() + timedelta(seconds=MINING_TOKEN_TTL)

        ad_reward_tokens_col.insert_one({
            "_id":        token_hash,
            "user_id":    user_id,
            "source":     "coin_mining",
            "created_at": datetime.utcnow(),
            "expires_at": expires_at,
        })

        return jsonify({
            "status":       "success",
            "token":        raw_token,
            "expires_in":   MINING_TOKEN_TTL,
            "ads_done":     ads_done,
            "ads_required": MINING_ADS_REQUIRED,
        })
    except Exception as exc:
        logger.error("mining_ad_token error for %s: %s", user_id, exc)
        return jsonify({"status": "error", "message": "Server error."}), 500


@app.route("/start_mining/<int:user_id>", methods=["POST"])
def start_mining_api(user_id: int):
    """
    Step 2: Dono ads dekhne ke baad yahan call karo — mining shuru hogi.
    Token consume hoga, mining_start_time set hogi.
    """
    if user_id <= 0:
        return jsonify({"status": "error", "message": "Invalid user ID."}), 400

    cfg = get_feature_config()
    if not cfg.get("mining_active"):
        return jsonify({"status": "locked", "message": "Coin Mining is currently locked by admin."}), 403

    if is_rate_limited(f"startmining_{user_id}", 20):
        return jsonify({"status": "error", "message": "Please wait before starting mining."}), 429

    data      = request.get_json(silent=True) or {}
    raw_token = (data.get("token") or "").strip()
    if not raw_token:
        return jsonify({"status": "error", "message": "Mining token missing. Watch the ad first."}), 400

    try:
        token_hash = hashlib.sha256(raw_token.encode()).hexdigest()
        token_doc  = ad_reward_tokens_col.find_one_and_delete({
            "_id":     token_hash,
            "user_id": user_id,
            "source":  "coin_mining",
        })
        if not token_doc:
            return jsonify({"status": "error", "message": "Invalid or already used mining token."}), 403
        if token_doc.get("expires_at") and token_doc["expires_at"] < datetime.utcnow():
            return jsonify({"status": "error", "message": "Mining token expired. Watch the ad again."}), 403

        user = users_col.find_one({"user_id": user_id})
        if not user:
            return jsonify({"status": "error", "message": "User not found."}), 404
        if user.get("blocked"):
            return jsonify({"status": "error", "message": "Your account has been blocked."}), 403

        today    = str(date.today())
        ads_date = user.get("mining_ads_date", "")
        ads_done = user.get("mining_ads_count", 0) if ads_date == today else 0
        new_ads  = ads_done + 1

        users_col.update_one(
            {"user_id": user_id},
            {"$set": {"mining_ads_count": new_ads, "mining_ads_date": today}},
        )

        # Agar dono ads dekh liye — mining shuru
        if new_ads >= MINING_ADS_REQUIRED:
            now = datetime.utcnow()
            users_col.update_one(
                {"user_id": user_id},
                {"$set": {
                    "mining_start_time": now.isoformat(),
                    "mining_ads_count":  0,
                    "mining_ads_date":   "",
                }},
            )
            collect_at = now + timedelta(hours=MINING_DURATION_HOURS)
            logger.info("User %s started mining. Collect at %s", user_id, collect_at.isoformat())
            return jsonify({
                "status":          "mining_started",
                "message":         f"\u26cf\ufe0f Mining started! Come back in {MINING_DURATION_HOURS} hour(s) to collect {MINING_REWARD} coins!",
                "collect_at_utc":  collect_at.isoformat(),
                "collect_seconds": MINING_DURATION_HOURS * 3600,
                "reward":          MINING_REWARD,
            })

        return jsonify({
            "status":       "ad_counted",
            "message":      f"Ad {new_ads}/{MINING_ADS_REQUIRED} counted! Watch {MINING_ADS_REQUIRED - new_ads} more ad(s) to start mining.",
            "ads_done":     new_ads,
            "ads_required": MINING_ADS_REQUIRED,
        })
    except Exception as exc:
        logger.error("start_mining_api error for %s: %s", user_id, exc)
        return jsonify({"status": "error", "message": "Server error."}), 500



@app.route("/upgrade_mining/<int:user_id>", methods=["POST"])
def upgrade_mining_api(user_id: int):
    """User apna mining level upgrade kare."""
    if user_id <= 0:
        return jsonify({"status": "error", "message": "Invalid user ID."}), 400
    if is_rate_limited(f"upgrade_mining_{user_id}", 10):
        return jsonify({"status": "error", "message": "Please wait before upgrading again."}), 429
    try:
        user = users_col.find_one({"user_id": user_id}, {"coins": 1, "mining_level": 1, "blocked": 1})
        if not user:
            return jsonify({"status": "error", "message": "User not found."}), 404
        if user.get("blocked"):
            return jsonify({"status": "error", "message": "Account blocked."}), 403
        current_level = int(user.get("mining_level", 1))
        next_level    = current_level + 1
        if next_level > 3:
            return jsonify({"status": "error", "message": "Already at max mining level (Level 3)! 🏆"}), 400
        cost = MINING_LEVEL_COSTS.get(next_level)
        if not cost:
            return jsonify({"status": "error", "message": "Invalid level."}), 400
        coins = int(user.get("coins", 0))
        if coins < cost:
            return jsonify({"status": "error", "message": f"Not enough coins! Level {next_level} costs {cost} coins. You have {coins}."}), 400

        # Atomic upgrade: include current_level in condition — prevents concurrent double-upgrade
        # If level already changed between read and update, modified_count == 0
        # Level 1 users ke document mein mining_level field hota hi nahi (default 1) —
        # pehle equality filter unpe kabhi match nahi karta tha, to upgrade hamesha 409 deta tha.
        if current_level == 1:
            _level_filter = {"$or": [{"mining_level": 1}, {"mining_level": {"$exists": False}}]}
        else:
            _level_filter = {"mining_level": current_level}
        upgraded = users_col.update_one(
            {"user_id": user_id, "blocked": {"$ne": True}, "coins": {"$gte": cost}, **_level_filter},
            {"$inc": {"coins": -cost}, "$set": {"mining_level": next_level}},
        )
        if upgraded.modified_count == 0:
            return jsonify({
                "status":  "error",
                "message": "Upgrade already processed or balance changed. Please refresh.",
            }), 409
        _invalidate_user_cache(user_id)
        reward = MINING_LEVEL_REWARDS.get(next_level, MINING_REWARD)
        logger.info("User %s upgraded mining to level %s (cost %s coins)", user_id, next_level, cost)
        return jsonify({
            "status":      "success",
            "message":     f"⚡ Mining upgraded to *Level {next_level}*! Now earn *{reward} coins* per session!",
            "new_level":   next_level,
            "new_reward":  reward,
            "coins_spent": cost,
        })
    except Exception as exc:
        logger.error("upgrade_mining_api error for %s: %s", user_id, exc)
        return jsonify({"status": "error", "message": "Server error."}), 500

@app.route("/collect_mining/<int:user_id>", methods=["POST"])
def collect_mining_api(user_id: int):
    """
    Step 3: 1 ghante baad collect karo — 30 coins milenge.
    """
    if user_id <= 0:
        return jsonify({"status": "error", "message": "Invalid user ID."}), 400

    cfg = get_feature_config()
    if not cfg.get("mining_active"):
        return jsonify({"status": "locked", "message": "Coin Mining is currently locked by admin."}), 403

    if is_rate_limited(f"collectmining_{user_id}", 10):
        return jsonify({"status": "error", "message": "Please wait before collecting."}), 429

    try:
        user = users_col.find_one(
            {"user_id": user_id},
            {"blocked": 1, "mining_start_time": 1, "mining_level": 1}
        )
        if not user:
            return jsonify({"status": "error", "message": "User not found."}), 404
        if user.get("blocked"):
            return jsonify({"status": "error", "message": "Your account has been blocked."}), 403

        mining_start_str = user.get("mining_start_time", "")
        if not mining_start_str:
            return jsonify({"status": "error", "message": "No active mining session. Start mining first!"}), 400

        try:
            mining_start_dt = datetime.fromisoformat(mining_start_str)
        except ValueError:
            return jsonify({"status": "error", "message": "Invalid mining session. Please start again."}), 400

        elapsed     = (datetime.utcnow() - mining_start_dt).total_seconds()
        required    = MINING_DURATION_HOURS * 3600

        if elapsed < required:
            remaining = int(required - elapsed)
            mins      = remaining // 60
            secs      = remaining % 60
            return jsonify({
                "status":  "not_ready",
                "message": f"Mining in progress! Collect in {mins}m {secs}s.",
                "data":    {"remaining_seconds": remaining},
            }), 400

        mining_level  = int(user.get("mining_level", 1))
        actual_reward = MINING_LEVEL_REWARDS.get(mining_level, MINING_REWARD)
        now = datetime.utcnow()
        # Atomic collect: mining_start_time wahi hona chahiye jo humne padha tha — do
        # parallel requests mein se sirf ek ko reward milega (doosri ka session ab clear hai).
        _collected = users_col.update_one(
            {"user_id": user_id, "blocked": {"$ne": True}, "mining_start_time": mining_start_str},
            {
                "$inc": {"coins": actual_reward},
                "$set": {
                    "mining_start_time":   "",
                    "last_mining_collect": now.isoformat(),
                    "mining_ads_count":    0,
                    "mining_ads_date":     "",
                },
            },
        )
        if _collected.modified_count == 0:
            return jsonify({"status": "error", "message": "Mining reward already collected."}), 409
        _invalidate_user_cache(user_id)
        logger.info("User %s collected mining reward: %s coins (level %s)", user_id, actual_reward, mining_level)
        # Referral commission — non-blocking, 10% to sponsor
        _fire_commission(user_id, actual_reward, "game", f"mining_{user_id}_{now.strftime('%Y%m%d%H%M%S')}")
        return jsonify({
            "status":  "success",
            "message": f"⛏️ Mining complete! *{actual_reward} coins* added to your balance! 🪙",
            "reward":  actual_reward,
            "mining_level": mining_level,
        })
    except Exception as exc:
        logger.error("collect_mining_api error for %s: %s", user_id, exc)
        return jsonify({"status": "error", "message": "Server error."}), 500


@app.route("/get_mining_status/<int:user_id>", methods=["GET"])
def get_mining_status_api(user_id: int):
    """Frontend ke liye mining ka current state."""
    cfg = get_feature_config()
    try:
        user = users_col.find_one(
            {"user_id": user_id},
            {"blocked": 1, "mining_start_time": 1, "mining_ads_count": 1,
             "mining_ads_date": 1, "last_mining_collect": 1,
             "mining_level": 1}   # BUG FIX A: ye field projection mein nahi thi
        )                          # is wajah se level 3 upgrade ke baad bhi hamesha 1 return hota tha
        if not user:
            return jsonify({"status": "error", "message": "User not found."}), 404

        now      = datetime.utcnow()
        today    = str(date.today())
        ads_date = user.get("mining_ads_date", "")
        ads_done = user.get("mining_ads_count", 0) if ads_date == today else 0

        mining_start_str   = user.get("mining_start_time", "")
        is_mining          = False
        collect_ready      = False
        remaining_seconds  = 0
        cooldown_remaining = 0

        if mining_start_str:
            try:
                mining_start_dt = datetime.fromisoformat(mining_start_str)
                elapsed         = (now - mining_start_dt).total_seconds()
                required        = MINING_DURATION_HOURS * 3600
                if elapsed < required:
                    is_mining         = True
                    remaining_seconds = int(required - elapsed)
                else:
                    collect_ready = True
            except ValueError:
                pass

        last_collect_str = user.get("last_mining_collect", "")
        if last_collect_str and not is_mining and not collect_ready:
            try:
                last_dt  = datetime.fromisoformat(last_collect_str)
                elapsed  = (now - last_dt).total_seconds()
                cooldown = MINING_COOLDOWN_SECS
                if elapsed < cooldown:
                    cooldown_remaining = int(cooldown - elapsed)
            except ValueError:
                pass

        mining_level  = int(user.get("mining_level", 1))
        actual_reward = MINING_LEVEL_REWARDS.get(mining_level, MINING_REWARD)

        return jsonify({
            "status":              "success",
            "mining_active":       cfg.get("mining_active", True),
            "is_mining":           is_mining,
            "collect_ready":       collect_ready,
            "remaining_seconds":   remaining_seconds,
            "cooldown_remaining":  cooldown_remaining,
            "ads_done":            ads_done,
            "ads_required":        MINING_ADS_REQUIRED,
            "mining_level":        mining_level,
            "reward":              actual_reward,
        })
    except Exception as exc:
        logger.error("get_mining_status error for %s: %s", user_id, exc)
        return jsonify({"status": "error", "message": "Server error."}), 500


# ============================================================
# 💣 BOMB BOX CHALLENGE — Web App API
# ============================================================

@app.route("/bomb_box_status/<int:user_id>", methods=["GET"])
def bomb_box_status_api(user_id: int):
    try:
        cfg = get_feature_config()
        if not cfg.get("bomb_box_active", True):
            return jsonify({"bomb_box_active": False})

        user = users_col.find_one({"user_id": user_id, "blocked": {"$ne": True}})
        if not user:
            return jsonify({"status": "error", "message": "User not found."}), 404

        last = bomb_box_col.find_one(
            {"user_id": user_id, "played": True},
            sort=[("timestamp", -1)]
        )
        cooldown_remaining = 0
        if last:
            elapsed = time.time() - last.get("timestamp", 0)
            cooldown_remaining = max(0, int(BOMB_BOX_COOLDOWN_SECS - elapsed))

        active_game = bomb_box_col.find_one({
            "user_id":  user_id,
            "played":   False,
            "timestamp": {"$gt": time.time() - BOMB_BOX_GAME_TTL},
        })

        return jsonify({
            "bomb_box_active":   True,
            "cooldown_remaining": cooldown_remaining,
            "active_game_id":    active_game["game_id"] if active_game else None,
        })
    except Exception as exc:
        logger.error("bomb_box_status error for %s: %s", user_id, exc)
        return jsonify({"status": "error", "message": "Server error."}), 500


@app.route("/bomb_box_token/<int:user_id>", methods=["POST"])
def bomb_box_token_api(user_id: int):
    try:
        cfg = get_feature_config()
        if not cfg.get("bomb_box_active", True):
            return jsonify({"status": "error", "message": "Bomb Box is currently locked."}), 403

        user = users_col.find_one({"user_id": user_id, "blocked": {"$ne": True}})
        if not user:
            return jsonify({"status": "error", "message": "User not found."}), 404

        last = bomb_box_col.find_one(
            {"user_id": user_id, "played": True},
            sort=[("timestamp", -1)]
        )
        if last:
            elapsed    = time.time() - last.get("timestamp", 0)
            remaining  = BOMB_BOX_COOLDOWN_SECS - elapsed
            if remaining > 0:
                mins = int(remaining // 60)
                secs = int(remaining % 60)
                return jsonify({
                    "status":  "cooldown",
                    "message": f"Cooldown active. Come back in {mins}m {secs}s.",
                }), 429

        # Ek waqt mein ek hi valid bomb-box token (tokens bank karke multi-start na ho)
        ad_reward_tokens_col.delete_many({"user_id": user_id, "type": "bomb_box"})
        token      = secrets.token_hex(16)
        expires_at = datetime.utcnow() + timedelta(seconds=BOMB_BOX_GAME_TTL)
        ad_reward_tokens_col.insert_one({
            "token":      token,
            "user_id":    user_id,
            "type":       "bomb_box",
            "expires_at": expires_at,
        })
        return jsonify({"status": "success", "token": token})
    except Exception as exc:
        logger.error("bomb_box_token error for %s: %s", user_id, exc)
        return jsonify({"status": "error", "message": "Server error."}), 500


@app.route("/bomb_box_start/<int:user_id>", methods=["POST"])
def bomb_box_start_api(user_id: int):
    """Wrapper: ek user ke liye ek waqt mein ek hi game start hoga."""
    _lock_key = f"bbstart_{user_id}"
    if not acquire_db_lock(_lock_key, 15):
        return jsonify({"status": "error", "message": "Game start ho raha hai. Thoda wait karo."}), 429
    try:
        return _bomb_box_start_impl(user_id)
    finally:
        release_db_lock(_lock_key)


def _bomb_box_start_impl(user_id: int):
    try:
        cfg = get_feature_config()
        if not cfg.get("bomb_box_active", True):
            return jsonify({"status": "error", "message": "Bomb Box is currently locked."}), 403

        data  = request.get_json(silent=True) or {}
        token = (data.get("token") or "").strip()
        if not token:
            return jsonify({"status": "error", "message": "Ad token required."}), 400

        now     = datetime.utcnow()
        tok_doc = ad_reward_tokens_col.find_one_and_delete({
            "token":      token,
            "user_id":    user_id,
            "type":       "bomb_box",
            "expires_at": {"$gt": now},
        })
        if not tok_doc:
            return jsonify({"status": "error", "message": "Invalid or expired ad token. Watch the ad again."}), 400

        user = users_col.find_one({"user_id": user_id, "blocked": {"$ne": True}})
        if not user:
            return jsonify({"status": "error", "message": "User not found."}), 404

        # Re-check cooldown
        last = bomb_box_col.find_one(
            {"user_id": user_id, "played": True},
            sort=[("timestamp", -1)]
        )
        if last:
            elapsed = time.time() - last.get("timestamp", 0)
            if BOMB_BOX_COOLDOWN_SECS - elapsed > 0:
                return jsonify({"status": "cooldown", "message": "Cooldown still active."}), 429

        # Agar pehle se ek valid (unplayed) game chal raha hai to wahi wapas do —
        # naya game banane se cooldown bypass hota tha.
        _active = bomb_box_col.find_one({
            "user_id":   user_id,
            "played":    False,
            "timestamp": {"$gt": time.time() - BOMB_BOX_GAME_TTL},
        })
        if _active:
            return jsonify({"status": "success", "game_id": _active["game_id"]})

        # Expire any stale (TTL se purane) active games
        bomb_box_col.update_many(
            {"user_id": user_id, "played": False},
            {"$set": {"played": True, "expired": True}},
        )

        game_id = secrets.token_hex(12)
        boxes   = _make_box_layout()
        bomb_box_col.insert_one({
            "game_id":   game_id,
            "user_id":   user_id,
            "boxes":     boxes,
            "played":    False,
            "timestamp": time.time(),
        })
        return jsonify({"status": "success", "game_id": game_id})
    except Exception as exc:
        logger.error("bomb_box_start error for %s: %s", user_id, exc)
        return jsonify({"status": "error", "message": "Server error."}), 500


@app.route("/bomb_box_pick/<int:user_id>", methods=["POST"])
def bomb_box_pick_api(user_id: int):
    try:
        data      = request.get_json(silent=True) or {}
        game_id   = (data.get("game_id")   or "").strip()
        box_index = data.get("box_index")

        if not game_id or box_index is None:
            return jsonify({"status": "error", "message": "game_id and box_index required."}), 400

        box_index = int(box_index)
        if box_index not in range(4):
            return jsonify({"status": "error", "message": "Invalid box index."}), 400

        if not users_col.find_one({"user_id": user_id, "blocked": {"$ne": True}}, {"_id": 1}):
            return jsonify({"status": "error", "message": "Account unavailable."}), 403

        now  = time.time()
        game = bomb_box_col.find_one_and_update(
            {
                "game_id":   game_id,
                "user_id":   user_id,
                "played":    False,
                "timestamp": {"$gt": now - BOMB_BOX_GAME_TTL},
            },
            {"$set": {"played": True, "pick": box_index, "result_time": now}},
            return_document=True,
        )

        if game is None:
            return jsonify({"status": "error", "message": "Game expired or already played. Start a new game."}), 400

        boxes     = game["boxes"]
        chosen    = boxes[box_index]
        box_type  = chosen["type"]
        coins_won = chosen["value"] if box_type == "reward" else 0

        if box_type == "reward":
            users_col.update_one({"user_id": user_id}, {"$inc": {"coins": coins_won}})
            _invalidate_user_cache(user_id)
            bomb_box_col.update_one({"game_id": game_id}, {"$set": {"coins_won": coins_won, "won": True}})
            message = random.choice(BOMB_BOX_FUN_WIN_MSGS)
            # Referral commission — non-blocking, 10% to sponsor
            _fire_commission(user_id, coins_won, "game", f"bombbox_{game_id}")
        else:
            bomb_box_col.update_one({"game_id": game_id}, {"$set": {"coins_won": 0, "won": False}})
            message = random.choice(BOMB_BOX_FUN_BOMB_MSGS)

        reveal      = [{"index": i, "type": b["type"], "value": b["value"]} for i, b in enumerate(boxes)]
        new_balance = (users_col.find_one({"user_id": user_id}) or {}).get("coins", 0)

        return jsonify({
            "status":      "success",
            "result":      box_type,
            "coins_won":   coins_won,
            "message":     message.replace("*", ""),
            "reveal":      reveal,
            "picked":      box_index,
            "new_balance": new_balance,
        })
    except Exception as exc:
        logger.error("bomb_box_pick error for %s: %s", user_id, exc)
        return jsonify({"status": "error", "message": "Server error."}), 500


# ============================================================
# REFERRAL COMMISSION API ENDPOINTS
# ============================================================

@app.route("/referral_dashboard/<int:user_id>", methods=["GET"])
def referral_dashboard_api(user_id: int):
    """Complete referral stats for the dashboard card."""
    try:
        user = users_col.find_one(
            {"user_id": user_id},
            {"blocked": 1, "milestone_claims": 1, "_id": 0},
        )
        if not user:
            return jsonify({"status": "error", "message": "User not found."}), 404
        if user.get("blocked"):
            return jsonify({"status": "error", "message": "Account suspended."}), 403

        today = str(date.today())

        # Total & active referral counts
        total_refs  = users_col.count_documents({"referred_by": str(user_id)})
        active_refs = users_col.count_documents({
            "referred_by": str(user_id),
            "coins":       {"$gte": ACTIVE_REF_MIN_COINS},
        })

        # Today's commission
        daily_agg     = list(referral_commissions_col.aggregate([
            {"$match": {"sponsor_id": user_id, "date": today}},
            {"$group": {"_id": None, "total": {"$sum": "$commission"}}},
        ]))
        today_commission = daily_agg[0]["total"] if daily_agg else 0

        # Lifetime commission
        lifetime_agg = list(referral_commissions_col.aggregate([
            {"$match": {"sponsor_id": user_id}},
            {"$group": {"_id": None, "total": {"$sum": "$commission"}}},
        ]))
        lifetime_commission = lifetime_agg[0]["total"] if lifetime_agg else 0

        daily_limit_remaining = max(0, COMMISSION_DAILY_LIMIT - today_commission)
        referral_link         = get_referral_link(user_id)

        # Milestone data with claim status
        claimed_list    = user.get("milestone_claims", [])
        milestones_data = []
        next_milestone  = None
        for ms in MILESTONES:
            is_claimed = ms["id"] in claimed_list
            claimable  = (not is_claimed) and (active_refs >= ms["count"])
            milestones_data.append({
                "id":        ms["id"],
                "count":     ms["count"],
                "reward":    ms["reward"],
                "badge":     ms["badge"],
                "claimed":   is_claimed,
                "claimable": claimable,
            })
            if next_milestone is None and not is_claimed:
                next_milestone = {
                    "id":        ms["id"],
                    "count":     ms["count"],
                    "reward":    ms["reward"],
                    "badge":     ms["badge"],
                    "claimable": claimable,
                    "progress":  min(active_refs, ms["count"]),
                }

        # Recent referrals list (last 10)
        recent_refs = list(
            users_col.find(
                {"referred_by": str(user_id)},
                {"user_id": 1, "username": 1, "coins": 1, "joined": 1, "_id": 0},
            ).sort("joined", -1).limit(10)
        )
        for r in recent_refs:
            r["active"] = r.get("coins", 0) >= ACTIVE_REF_MIN_COINS

        return jsonify({
            "status": "success",
            "data": {
                "total_referrals":       total_refs,
                "active_referrals":      active_refs,
                "today_commission":      today_commission,
                "lifetime_commission":   lifetime_commission,
                "daily_limit_remaining": daily_limit_remaining,
                "daily_limit":           COMMISSION_DAILY_LIMIT,
                "commission_rate_pct":   int(COMMISSION_RATE * 100),
                "active_min_coins":      ACTIVE_REF_MIN_COINS,
                "referral_link":         referral_link,
                "milestones":            milestones_data,
                "next_milestone":        next_milestone,
                "recent_referrals":      recent_refs,
            },
        })
    except Exception as exc:
        logger.error("referral_dashboard_api error for %s: %s", user_id, exc)
        return jsonify({"status": "error", "message": "Server error."}), 500


@app.route("/referral_commission_history/<int:user_id>", methods=["GET"])
def referral_commission_history_api(user_id: int):
    """Paginated commission history for the sponsor."""
    try:
        user = users_col.find_one({"user_id": user_id}, {"blocked": 1, "_id": 0})
        if not user:
            return jsonify({"status": "error", "message": "User not found."}), 404
        if user.get("blocked"):
            return jsonify({"status": "error", "message": "Account suspended."}), 403

        page  = max(1, int(request.args.get("page", 1)))
        limit = 20
        skip  = (page - 1) * limit

        history = list(
            referral_commissions_col.find(
                {"sponsor_id": user_id},
                {"_id": 0, "event_id": 0, "sponsor_id": 0},
            ).sort("timestamp", -1).skip(skip).limit(limit)
        )

        for h in history:
            if isinstance(h.get("timestamp"), datetime):
                h["timestamp"] = h["timestamp"].strftime("%d %b %Y, %H:%M")

        total = referral_commissions_col.count_documents({"sponsor_id": user_id})
        return jsonify({"status": "success", "data": history, "page": page, "total": total})
    except Exception as exc:
        logger.error("referral_commission_history_api error for %s: %s", user_id, exc)
        return jsonify({"status": "error", "message": "Server error."}), 500


@app.route("/claim_milestone/<int:user_id>", methods=["POST"])
def claim_milestone_api(user_id: int):
    """Claim a one-time milestone reward when active referral count is reached."""
    data         = request.get_json(silent=True) or {}
    milestone_id = sanitize_text(data.get("milestone_id", ""))

    if not milestone_id:
        return jsonify({"status": "error", "message": "milestone_id required."}), 400

    ms = next((m for m in MILESTONES if m["id"] == milestone_id), None)
    if not ms:
        return jsonify({"status": "error", "message": "Invalid milestone."}), 400

    if is_rate_limited(f"milestone_{user_id}", 10):
        return jsonify({"status": "error", "message": "Please wait before claiming."}), 429

    try:
        user = users_col.find_one(
            {"user_id": user_id},
            {"blocked": 1, "milestone_claims": 1, "_id": 0},
        )
        if not user:
            return jsonify({"status": "error", "message": "User not found."}), 404
        if user.get("blocked"):
            return jsonify({"status": "error", "message": "Account suspended."}), 403

        if milestone_id in user.get("milestone_claims", []):
            return jsonify({"status": "error", "message": "Milestone already claimed!"}), 400

        active_refs = users_col.count_documents({
            "referred_by": str(user_id),
            "coins":       {"$gte": ACTIVE_REF_MIN_COINS},
        })
        if active_refs < ms["count"]:
            needed = ms["count"] - active_refs
            return jsonify({
                "status":  "error",
                "message": f"Need {needed} more active referral(s) for this milestone.",
            }), 400

        # Atomic claim — $ne guard prevents double-claim
        upd = users_col.update_one(
            {"user_id": user_id, "milestone_claims": {"$ne": milestone_id}},
            {
                "$inc":    {"coins": ms["reward"]},
                "$addToSet": {"milestone_claims": milestone_id},
            },
        )
        if upd.modified_count == 0:
            return jsonify({"status": "error", "message": "Milestone already claimed!"}), 400

        if ms["badge"]:
            users_col.update_one({"user_id": user_id}, {"$set": {"badge": ms["badge"]}})

        if ms["reward"] > 0:
            msg = f"🎉 Milestone unlocked! +{ms['reward']} coins added to your wallet!"
        else:
            msg = "🏆 VIP Badge unlocked! You're now a VIP member!"

        return jsonify({"status": "success", "message": msg, "reward": ms["reward"], "badge": ms["badge"]})
    except Exception as exc:
        logger.error("claim_milestone_api error for %s: %s", user_id, exc)
        return jsonify({"status": "error", "message": "Server error."}), 500


# ============================================================
# TOURNAMENT HUB API ENDPOINTS
# ============================================================

def _fmt_ist(dt, fmt: str = "%d %b %Y, %I:%M %p") -> str:
    """UTC datetime (DB me stored) ko IST me convert karke string banao."""
    try:
        return (dt + timedelta(hours=5, minutes=30)).strftime(fmt) + " IST"
    except Exception:
        return ""


def _parse_tournament_datetime(date_str: str, time_str: str):
    """Best-effort parse of the free-text Date + Time fields (as typed by the
    admin in /createtournament, e.g. "20 June 2026" + "7:00 PM") into a UTC
    datetime — used only to drive the registration-open countdown timer.
    Admin is assumed to type IST (matches the rest of the bot's convention).
    Returns None if it can't confidently parse — the countdown is then just
    hidden on the frontend, nothing else breaks.
    """
    date_str = (date_str or "").strip()
    time_str = (time_str or "").strip()
    if not date_str or not time_str:
        return None
    date_formats = ["%d %B %Y", "%d %b %Y", "%d/%m/%Y", "%Y-%m-%d", "%d-%m-%Y"]
    time_formats = ["%I:%M %p", "%I:%M%p", "%I %p", "%H:%M"]
    IST_OFFSET = timedelta(hours=5, minutes=30)
    for df in date_formats:
        for tf in time_formats:
            try:
                dt_naive = datetime.strptime(f"{date_str} {time_str}", f"{df} {tf}")
                return dt_naive - IST_OFFSET  # IST → UTC for storage
            except ValueError:
                continue
    return None


def _team_size_for_mode(mode: str) -> int:
    """Solo = 1 player, Duo = 2, Squad = 4 (ek registration = ek team = ek slot)."""
    m = (mode or "Solo").strip().lower()
    return 4 if m == "squad" else 2 if m == "duo" else 1


def _tournament_slots(t: dict) -> int:
    """Total team slots. Purane tournaments mein sirf max_players tha (wo slots hi the)."""
    return int(t.get("max_slots", t.get("max_players", 0)) or 0)


def _fee_label(t) -> str:
    """Entry fee ka readable text: Free / ₹X / X 🪙 / ₹X + Y 🪙."""
    c = int(t.get("entry_fee", 0) or 0)
    r = round(float(t.get("entry_fee_rupees", 0) or 0), 2)
    parts = []
    if r > 0: parts.append(f"₹{r:g}")
    if c > 0: parts.append(f"{c} 🪙")
    return " + ".join(parts) if parts else "Free"


def _format_tournament(t, include_registrations=True):
    """Tournament dict ko user-friendly format mein convert karo."""
    if not t:
        return None
    t = dict(t)
    t.pop("_id", None)
    tid = t.get("tournament_id", "")

    t["max_slots"] = _tournament_slots(t)
    t["team_size"] = _team_size_for_mode(t.get("mode", "Solo"))
    if include_registrations:
        reg_count = tournament_registrations_col.count_documents({"tournament_id": tid})
        t["registered_count"] = reg_count
        t["slots_remaining"]  = max(0, t["max_slots"] - reg_count)

    # SECURITY: room credentials public tournament API se KABHI nahi jaate.
    # Ye sirf /tournament/<tid>/rounds se milte hain — wo bhi sirf registered + verified user ko.
    t.pop("room_id",       None)
    t.pop("room_password", None)

    # BUG-FREE ADD-ON: expose match_time as ISO 8601 (UTC) separately, since the
    # generic human-readable format below isn't reliably parseable in JS. Powers
    # the "registration open → match live" countdown timer on the tournament card.
    if isinstance(t.get("match_time"), datetime):
        t["match_time_iso"] = t["match_time"].strftime("%Y-%m-%dT%H:%M:%SZ")

    # datetime → string
    for k in list(t.keys()):
        if isinstance(t[k], datetime):
            t[k] = t[k].strftime("%d %b %Y, %H:%M UTC")
    return t


COMPLETED_VISIBLE_HOURS = 24   # completed tournament itne ghante users ko dikhta hai (winners dekhne ke liye)


def _public_tournament_filter() -> dict:
    """Users ko dikhne wale tournaments: active, hidden nahi, aur completed hai to sirf kuch ghante."""
    cutoff = datetime.utcnow() - timedelta(hours=COMPLETED_VISIBLE_HOURS)
    return {
        "active": True,
        "hidden_from_list": {"$ne": True},
        "$or": [
            {"status": {"$ne": "completed"}},
            {"completed_at": {"$gt": cutoff}},
        ],
    }


@app.route("/tournament", methods=["GET"])
def get_tournament_api():
    """Saare active tournaments ki list return karo."""
    try:
        raw_list = list(
            tournaments_col.find(_public_tournament_filter(), {"_id": 0})
            .sort("created_at", 1)
            .limit(MAX_TOURNAMENTS)
        )
        tournaments = [_format_tournament(t) for t in raw_list]
        return jsonify({"status": "success", "tournaments": tournaments})
    except Exception as exc:
        logger.error("get_tournament_api error: %s", exc)
        return jsonify({"status": "error", "message": "Server error."}), 500


@app.route("/tournament/<string:tid>", methods=["GET"])
def get_single_tournament_api(tid: str):
    """Ek specific tournament ka full data + winners return karo."""
    try:
        t = tournaments_col.find_one({"tournament_id": tid, "active": True}, {"_id": 0})
        if not t:
            return jsonify({"status": "error", "message": "Tournament not found."}), 404

        winners = []
        if t.get("status") == "completed":
            winners = list(
                tournament_winners_col.find(
                    {"tournament_id": tid},
                    {"_id": 0},
                ).sort("rank", 1)
            )
        return jsonify({
            "status":     "success",
            "tournament": _format_tournament(t),
            "winners":    winners,
        })
    except Exception as exc:
        logger.error("get_single_tournament_api error for %s: %s", tid, exc)
        return jsonify({"status": "error", "message": "Server error."}), 500


@app.route("/tournament/register", methods=["POST"])
def tournament_register_api():
    """Wrapper: ek tournament ki registrations serialize hoti hain (slot overfill / double-charge se bachne ke liye)."""
    _body = request.get_json(silent=True) or {}
    _tid  = sanitize_text(_body.get("tournament_id", ""), max_length=60)
    if not _tid:
        return _tournament_register_impl()
    _lock_key = f"treg_{_tid}"
    _got = False
    for _ in range(10):                      # max ~2 sec wait (registrations ms mein khatam hoti hain)
        if acquire_db_lock(_lock_key, 15):
            _got = True
            break
        time.sleep(0.2)
    if not _got:
        return jsonify({"status": "error", "message": "Registrations busy hain, 2 second baad dobara try karo."}), 429
    try:
        return _tournament_register_impl()
    finally:
        release_db_lock(_lock_key)


def _tournament_register_impl():
    """User ko specific tournament mein register karo (tournament_id required).
    Solo mode:  { user_id, tournament_id, ff_uid, ff_nickname }
    Squad mode: { user_id, tournament_id, team_name, members: [{ff_uid, ff_nickname}, ...] }
    """
    data = request.get_json(silent=True) or {}
    try:
        user_id = int(data.get("user_id"))
    except (TypeError, ValueError):
        return jsonify({"status": "error", "message": "Invalid user ID."}), 400

    tid = sanitize_text(data.get("tournament_id", ""), max_length=60)
    if not tid:
        return jsonify({"status": "error", "message": "tournament_id required."}), 400

    if is_rate_limited(f"tourney_reg_{user_id}", 15):
        return jsonify({"status": "error", "message": "Please wait before retrying."}), 429

    fee_deducted = 0   # entry fee (coins) jo kat chuki hai — kisi bhi failure par wapas karni hai
    fee_deducted_r = 0.0   # entry fee (rupees) jo kat chuki hai
    fee_wallet = "entry_wallet"   # kis wallet se kati: entry_wallet (default) ya rupees (winnings)
    try:
        user = users_col.find_one({"user_id": user_id}, {"blocked": 1, "username": 1, "_id": 0})
        if not user:
            return jsonify({"status": "error", "message": "User not found."}), 404
        if user.get("blocked"):
            return jsonify({"status": "error", "message": "Account suspended."}), 403

        t = tournaments_col.find_one({"tournament_id": tid, "active": True})
        if not t:
            return jsonify({"status": "error", "message": "Tournament not found."}), 404

        if t.get("status") != "registration_open":
            state_label = TOURNAMENT_STATE_LABELS.get(t.get("status", ""), "Unavailable")
            return jsonify({"status": "error", "message": f"Registration is not open. Status: {state_label}"}), 400

        # Slot check
        reg_count = tournament_registrations_col.count_documents({"tournament_id": tid})
        _slots = _tournament_slots(t)
        if _slots > 0 and reg_count >= _slots:
            return jsonify({"status": "error", "message": "Tournament is full! No slots remaining."}), 400

        # Duplicate check (same user_id = same leader)
        existing = tournament_registrations_col.find_one({"tournament_id": tid, "user_id": user_id})
        if existing:
            return jsonify({"status": "error", "message": "You are already registered for this tournament!"}), 400

        # ── Determine mode: Solo / Duo / Squad ──
        mode     = (t.get("mode", "Solo") or "Solo").strip().lower()
        is_duo   = (mode == "duo")
        is_squad = (mode == "squad")
        is_team  = is_duo or is_squad

        if is_team:
            # ── Duo / Squad registration ──
            team_name   = sanitize_text(data.get("team_name", ""), max_length=40).strip()
            raw_members = data.get("members", [])

            if not team_name:
                return jsonify({"status": "error", "message": "Team name required."}), 400

            # Member count limits per mode
            min_m = 2 if is_duo else 4      # Squad: 4 players compulsory
            max_m = 2 if is_duo else 4

            if not isinstance(raw_members, list) or len(raw_members) < min_m:
                return jsonify({"status": "error", "message": f"{'Duo' if is_duo else 'Squad'} ke liye exactly {min_m} members chahiye."}), 400
            if len(raw_members) > max_m:
                return jsonify({"status": "error", "message": f"{'Duo' if is_duo else 'Squad'} mein maximum {max_m} members allowed hain."}), 400

            members = []
            for i, m in enumerate(raw_members, 1):
                m_uid  = sanitize_text(str(m.get("ff_uid",  "") or ""), max_length=30).strip()
                m_nick = sanitize_text(str(m.get("ff_nickname", "") or ""), max_length=40).strip()
                if not m_uid or not m_nick:
                    return jsonify({"status": "error", "message": f"Member {i}: FF UID aur FF Name dono chahiye."}), 400
                if not re.match(r"^\d{5,15}$", m_uid):
                    return jsonify({"status": "error", "message": f"Member {i}: FF UID sirf 5-15 digits hona chahiye."}), 400
                members.append({"ff_uid": m_uid, "ff_nickname": m_nick})

            # Ek hi FF UID team me do baar nahi ho sakta
            if len({m["ff_uid"] for m in members}) != len(members):
                return jsonify({"status": "error", "message": "Team me same FF UID do baar nahi ho sakta. Sabke alag UID daalo."}), 400

            reg_type = "duo" if is_duo else "squad"
            reg_doc  = {
                "tournament_id":     tid,
                "user_id":           user_id,
                "username":          user.get("username", "Unknown"),
                "registration_type": reg_type,
                "team_name":         team_name,
                "members":           members,
                "registered_at":     datetime.utcnow(),
                "status":            "registered",
                "entry_fee_paid":    0,
            }
        else:
            # ── Solo registration ──
            ff_uid      = sanitize_text(data.get("ff_uid", ""), max_length=30).strip()
            ff_nickname = sanitize_text(data.get("ff_nickname", ""), max_length=40).strip()
            if not ff_uid or not ff_nickname:
                return jsonify({"status": "error", "message": "FF UID and Nickname are required."}), 400
            if not re.match(r"^\d{5,15}$", ff_uid):
                return jsonify({"status": "error", "message": "FF UID must be 5-15 digits only."}), 400

            reg_doc = {
                "tournament_id":     tid,
                "user_id":           user_id,
                "username":          user.get("username", "Unknown"),
                "registration_type": "solo",
                "ff_uid":            ff_uid,
                "ff_nickname":       ff_nickname,
                "registered_at":     datetime.utcnow(),
                "status":            "registered",
                "entry_fee_paid":    0,
            }

        # ── Entry fee: coins / rupees / dono — ek hi atomic update me deduct ──
        # Formats: Free (dono 0) | Only Rupees | Rupees + Coins | Only Coins
        entry_fee   = int(t.get("entry_fee", 0) or 0)
        entry_fee_r = round(float(t.get("entry_fee_rupees", 0) or 0), 2)
        # User chune: "entry" (Entry Wallet, default) ya "winnings" (Winnings Wallet = rupees field)
        fee_wallet  = "rupees" if str(data.get("pay_from", "entry")).lower() == "winnings" else "entry_wallet"
        wallet_name = "Winnings Wallet" if fee_wallet == "rupees" else "Entry Wallet"
        if entry_fee > 0 or entry_fee_r > 0:
            cond = {"user_id": user_id, "blocked": {"$ne": True}}
            inc  = {}
            if entry_fee > 0:
                cond["coins"] = {"$gte": entry_fee}
                inc["coins"]  = -entry_fee
            if entry_fee_r > 0:
                cond[fee_wallet] = {"$gte": entry_fee_r}
                inc[fee_wallet]  = -entry_fee_r
            # Ek hi document par ek update = coins aur rupees dono saath katenge ya dono nahi
            deduct_result = users_col.find_one_and_update(cond, {"$inc": inc}, return_document=True)
            if not deduct_result:
                u_bal = users_col.find_one({"user_id": user_id}, {"coins": 1, fee_wallet: 1, "_id": 0}) or {}
                bal_c = int(u_bal.get("coins", 0) or 0)
                bal_r = round(float(u_bal.get(fee_wallet, 0) or 0), 2)
                need  = []
                if entry_fee > 0:   need.append(f"{entry_fee} 🪙")
                if entry_fee_r > 0: need.append(f"₹{entry_fee_r:g}")
                have  = []
                if entry_fee > 0:   have.append(f"{bal_c} 🪙")
                if entry_fee_r > 0: have.append(f"₹{bal_r:g} ({wallet_name})")
                return jsonify({
                    "status":  "error",
                    "message": f"Insufficient balance! The entry fee is {' + '.join(need)} and you have {' + '.join(have)}.",
                }), 400
            fee_deducted   = entry_fee
            fee_deducted_r = entry_fee_r
            _invalidate_user_cache(user_id)
            logger.info("Tournament fee deducted: user=%s coins=%s rupees=%s tournament=%s", user_id, entry_fee, entry_fee_r, tid)

        reg_doc["entry_fee_paid"]         = entry_fee
        reg_doc["entry_fee_rupees_paid"]  = entry_fee_r
        reg_doc["entry_fee_wallet"]       = fee_wallet if entry_fee_r > 0 else ""

        # Auto-assign unique Team ID (T001, T002, ...) per tournament using atomic counter
        updated_t = tournaments_col.find_one_and_update(
            {"tournament_id": tid},
            {"$inc": {"team_id_counter": 1}},
            return_document=True,
            projection={"team_id_counter": 1},
        )
        counter = int((updated_t or {}).get("team_id_counter", 1))
        team_id = format_team_id(counter)
        reg_doc["team_id"] = team_id

        tournament_registrations_col.insert_one(reg_doc)
        logger.info("Tournament reg: user=%s type=%s tournament=%s fee=%s team_id=%s", user_id, "squad" if is_squad else "solo", tid, entry_fee, team_id)

        _fm = []
        if entry_fee > 0:   _fm.append(f"{entry_fee} coins")
        if entry_fee_r > 0: _fm.append(f"₹{entry_fee_r:g}")
        fee_msg  = f" {' + '.join(_fm)} deducted as entry fee." if _fm else ""
        type_msg = "🎉 Duo registered!" if is_duo else "🎉 Squad registered!" if is_squad else "🎉 Registration successful!"
        return jsonify({
            "status":   "success",
            "message":  f"{type_msg}{fee_msg} Good luck in the tournament!",
            "team_id":  team_id,
        })
    except pymongo.errors.DuplicateKeyError:
        # BUG FIX: entry fee was already deducted (atomic $inc above) before this
        # insert ran. A same-user double-submit race can hit this branch after
        # the coins are gone but with no registration recorded — refund so the
        # race costs the user nothing.
        if fee_deducted > 0 or fee_deducted_r > 0:
            try:
                users_col.update_one({"user_id": user_id}, {"$inc": {"coins": fee_deducted, fee_wallet: fee_deducted_r}})
                _invalidate_user_cache(user_id)
                logger.warning("Duplicate tournament registration race: refunded %s coins + Rs %s to user=%s tournament=%s", fee_deducted, fee_deducted_r, user_id, tid)
            except Exception:
                logger.error("Failed to refund entry fee after duplicate registration race: user=%s tournament=%s", user_id, tid)
        return jsonify({"status": "error", "message": "You are already registered!"}), 400
    except Exception as exc:
        logger.error("tournament_register_api error for %s: %s", user_id, exc)
        # Fee kat chuki thi par registration save nahi hui — coins wapas karo
        if fee_deducted > 0 or fee_deducted_r > 0:
            try:
                users_col.update_one({"user_id": user_id}, {"$inc": {"coins": fee_deducted, fee_wallet: fee_deducted_r}})
                _invalidate_user_cache(user_id)
                logger.warning("Registration failed, refunded %s coins + Rs %s to user=%s tournament=%s", fee_deducted, fee_deducted_r, user_id, tid)
                return jsonify({"status": "error", "message": "Server error. Aapka entry fee wapas kar diya gaya hai, dobara try karo."}), 500
            except Exception:
                logger.error("CRITICAL: refund failed after registration error: user=%s fee=%s tournament=%s", user_id, fee_deducted, tid)
        return jsonify({"status": "error", "message": "Server error."}), 500



# ============================================================
# 📊 TOURNAMENT LEADERBOARD + ROUNDS — API Endpoints
# ============================================================


@app.route("/tournament/<string:tid>/rounds", methods=["GET"])
def tournament_rounds_api(tid: str):
    """Tournament ke saare rounds ki list return karo."""
    try:
        t = tournaments_col.find_one({"tournament_id": tid, "active": True}, {"_id": 0})
        if not t:
            return jsonify({"status": "error", "message": "Tournament not found."}), 404

        # SECURITY FIX: this endpoint was fully public with no auth — anyone who
        # knew (or guessed) the tournament_id could fetch a live round's
        # room_id/room_password without ever registering. Now room credentials
        # only go out to a user_id that's an actual registered participant.
        is_registered = False
        try:
            req_user_id = int(request.args.get("user_id", 0))
        except (TypeError, ValueError):
            req_user_id = 0
        if req_user_id:
            is_registered = tournament_registrations_col.find_one(
                {"tournament_id": tid, "user_id": req_user_id}, {"_id": 1}
            ) is not None

        rounds = list(
            tournament_rounds_col.find(
                {"tournament_id": tid}, {"_id": 0}
            ).sort("round_no", 1)
        )
        for r in rounds:
            for k in ("started_at", "ended_at"):
                if r.get(k) and hasattr(r[k], "isoformat"):
                    r[k] = r[k].isoformat()
            # Hide room credentials unless round is live AND caller is registered
            if r.get("status") != "live" or not is_registered:
                r.pop("room_id",       None)
                r.pop("room_password", None)
        # Tournament-level (global) room — sirf match_live + registered user ko
        room = None
        if is_registered and t.get("status") == "match_live" and t.get("room_id"):
            room = {"room_id": t.get("room_id"), "room_password": t.get("room_password", "")}
        return jsonify({
            "status":        "success",
            "tournament_id": tid,
            "total_rounds":  int(t.get("total_rounds", 1)),
            "current_round": int(t.get("current_round", 0)),
            "rounds":        rounds,
            "room":          room,
        })
    except Exception as exc:
        logger.error("tournament_rounds_api error for %s: %s", tid, exc)
        return jsonify({"status": "error", "message": "Server error."}), 500


@app.route("/admin/tournament/round/room", methods=["POST"])
def admin_set_round_room_api():
    """Admin API: Specific round ke liye Room ID & Password set karo.
    Body: { tournament_id, round_no, room_id, room_password }
    """
    if not check_admin_token(request):
        return jsonify({"status": "error", "message": "Unauthorized."}), 401
    data     = request.get_json(silent=True) or {}
    tid      = sanitize_text(data.get("tournament_id", ""), 50)
    room_id  = sanitize_text(data.get("room_id", ""), 50)
    room_pwd = sanitize_text(data.get("room_password", ""), 50)
    try:
        round_no_val = int(data.get("round_no", 0))
    except (ValueError, TypeError):
        return jsonify({"status": "error", "message": "round_no must be an integer."}), 400
    if not tid or not room_id or not room_pwd or round_no_val < 1:
        return jsonify({
            "status":  "error",
            "message": "tournament_id, round_no, room_id, room_password sab required hain.",
        }), 400
    try:
        t = tournaments_col.find_one({"tournament_id": tid, "active": True})
        if not t:
            return jsonify({"status": "error", "message": "Tournament not found."}), 404
        tournament_rounds_col.update_one(
            {"tournament_id": tid, "round_no": round_no_val},
            {"$set": {"room_id": room_id, "room_password": room_pwd}},
            upsert=True,
        )
        logger.info("Admin API: set round room for %s round %d", tid, round_no_val)
        return jsonify({"status": "success", "message": f"Round {round_no_val} room credentials set."})
    except Exception as exc:
        logger.error("admin_set_round_room_api error: %s", exc)
        return jsonify({"status": "error", "message": "Server error."}), 500


@app.route("/tournament/<string:tid>/rounds/<int:round_no>", methods=["GET"])
def tournament_single_round_api(tid: str, round_no: int):
    """Specific round ki details return karo — room credentials sirf live round
    mein, aur sirf registered participant ko dikhenge (?user_id=<id>)."""
    try:
        t = tournaments_col.find_one({"tournament_id": tid, "active": True}, {"_id": 0})
        if not t:
            return jsonify({"status": "error", "message": "Tournament not found."}), 404
        r = tournament_rounds_col.find_one(
            {"tournament_id": tid, "round_no": round_no}, {"_id": 0}
        )
        if not r:
            return jsonify({"status": "error", "message": "Round not found."}), 404
        for k in ("started_at", "ended_at"):
            if r.get(k) and hasattr(r[k], "isoformat"):
                r[k] = r[k].isoformat()

        # SECURITY FIX: same leak as /tournament/<tid>/rounds — require the
        # caller to be a registered participant before handing out room creds.
        is_registered = False
        try:
            req_user_id = int(request.args.get("user_id", 0))
        except (TypeError, ValueError):
            req_user_id = 0
        if req_user_id:
            is_registered = tournament_registrations_col.find_one(
                {"tournament_id": tid, "user_id": req_user_id}, {"_id": 1}
            ) is not None

        if r.get("status") != "live" or not is_registered:
            r.pop("room_id",       None)
            r.pop("room_password", None)
        return jsonify({
            "status":        "success",
            "tournament_id": tid,
            "round":         r,
            "total_rounds":  int(t.get("total_rounds", 1)),
            "current_round": int(t.get("current_round", 0)),
        })
    except Exception as exc:
        logger.error("tournament_single_round_api error for %s round %d: %s", tid, round_no, exc)
        return jsonify({"status": "error", "message": "Server error."}), 500



@app.route("/tournament/my_registration/<int:user_id>", methods=["GET"])
def my_tournament_registration_api(user_id: int):
    """User ki specific tournament registration check karo (?tournament_id=<tid>)."""
    try:
        tid = request.args.get("tournament_id", "").strip()
        if not tid:
            return jsonify({"status": "success", "registered": False})
        reg = tournament_registrations_col.find_one(
            {"tournament_id": tid, "user_id": user_id},
            {"_id": 0, "tournament_id": 0},
        )
        if not reg:
            return jsonify({"status": "success", "registered": False})
        if isinstance(reg.get("registered_at"), datetime):
            reg["registered_at"] = _fmt_ist(reg["registered_at"])
        return jsonify({"status": "success", "registered": True, "data": reg})
    except Exception as exc:
        logger.error("my_tournament_registration_api error for %s: %s", user_id, exc)
        return jsonify({"status": "error", "message": "Server error."}), 500


@app.route("/admin/tournaments", methods=["GET"])
def admin_list_tournaments_api():
    """Admin: saare tournaments (active + inactive) ki list."""
    if not check_admin_token(request):
        return jsonify({"status": "error"}), 401
    try:
        raw = list(tournaments_col.find({}, {"_id": 0}).sort("created_at", -1))
        result = []
        for t in raw:
            tid      = t.get("tournament_id", "")
            reg_cnt  = tournament_registrations_col.count_documents({"tournament_id": tid})
            for k in list(t.keys()):
                if isinstance(t[k], datetime):
                    t[k] = t[k].strftime("%d %b %Y, %H:%M UTC")
            t["registered_count"] = reg_cnt
            result.append(t)
        return jsonify({"status": "success", "data": result, "total": len(result)})
    except Exception as exc:
        logger.error("admin_list_tournaments_api error: %s", exc)
        return jsonify({"status": "error", "message": "Server error."}), 500


@app.route("/admin/tournament", methods=["POST"])
def admin_create_tournament_api():
    """Admin: tournament create ya update karo (max 5 active at once)."""
    if not check_admin_token(request):
        return jsonify({"status": "error"}), 401
    data = request.get_json(silent=True) or {}
    try:
        tid = sanitize_text(data.get("tournament_id", f"t_{int(time.time())}"))

        # Check if this is a new tournament (not already existing)
        existing = tournaments_col.find_one({"tournament_id": tid})
        if not existing:
            # Count currently active tournaments
            active_count = tournaments_col.count_documents({"active": True, "status": {"$ne": "completed"}})
            if active_count >= MAX_TOURNAMENTS:
                return jsonify({
                    "status":  "error",
                    "message": f"Maximum {MAX_TOURNAMENTS} active tournaments allowed. Pehle kisi existing tournament ko delete/deactivate karo.",
                }), 400

        # BUG FIX T5: total_rounds aur current_round REST API mein missing the.
        # Ab ye fields bhi $set mein hain — multi-round tournaments REST API se bhi ban sakenge.
        new_total_rounds = max(1, min(10, int(data.get("total_rounds", existing.get("total_rounds", 1) if existing else 1))))

        set_doc = {
            "tournament_id":  tid,
            "title":          sanitize_text(data.get("title", "Free Fire Tournament"), max_length=100),
            "mode":           sanitize_text(data.get("mode", "Squad"), max_length=30),
            "map":            sanitize_text(data.get("map", "Bermuda"), max_length=30),
            "date":           sanitize_text(data.get("date", ""), max_length=30),
            "time":           sanitize_text(data.get("time", ""), max_length=30),
            "entry_fee":      max(0, int(data.get("entry_fee", 0) or 0)),
            "entry_fee_rupees": max(0.0, round(float(data.get("entry_fee_rupees", existing.get("entry_fee_rupees", 0) if existing else 0) or 0), 2)),
            "max_slots":      max(1, int(data.get("max_slots", data.get("max_players", 12)))),
            "max_players":    max(1, int(data.get("max_slots", data.get("max_players", 12))))
                              * _team_size_for_mode(sanitize_text(data.get("mode", "Squad"), max_length=30)),
            "prize_pool":     sanitize_text(data.get("prize_pool", ""), max_length=200),
            "kill_prize":     max(0, int(data.get("kill_prize", existing.get("kill_prize", 0) if existing else 0) or 0)),
            "description":    sanitize_text(data.get("description", ""), max_length=600),
            # Update karte waqt prizes/room wipe na ho: bheje na ho to purane rakho
            "prizes":         data.get("prizes", existing.get("prizes", []) if existing else []),
            "match_time":     _parse_tournament_datetime(sanitize_text(data.get("date", ""), max_length=30),
                                                         sanitize_text(data.get("time", ""), max_length=30))
                              or (existing.get("match_time") if existing else None),
            "total_rounds":   new_total_rounds,
            "status":         data.get("status", "coming_soon") if existing else "coming_soon",
            "active":         True,
            "created_at":     existing.get("created_at", datetime.utcnow()) if existing else datetime.utcnow(),
            "updated_at":     datetime.utcnow(),
            "created_by":     ADMIN_ID,
        }
        tournaments_col.update_one(
            {"tournament_id": tid},
            {
                "$set":      set_doc,
                # current_round aur team_id_counter sirf naye tournament mein initialize karo
                "$setOnInsert": {"current_round": 0, "team_id_counter": 0},
            },
            upsert=True,
        )
        action = "updated" if existing else "created"
        return jsonify({"status": "success", "message": f"Tournament '{tid}' {action}.", "tournament_id": tid})
    except Exception as exc:
        logger.error("admin_create_tournament_api error: %s", exc)
        return jsonify({"status": "error", "message": "Server error."}), 500


@app.route("/admin/tournament/<string:tid>", methods=["DELETE"])
def admin_delete_tournament_api(tid: str):
    """Admin: tournament delete karo (tournament_id se)."""
    if not check_admin_token(request):
        return jsonify({"status": "error"}), 401
    try:
        res = tournaments_col.delete_one({"tournament_id": tid})
        if res.deleted_count == 0:
            return jsonify({"status": "error", "message": "Tournament not found."}), 404
        logger.info("Admin deleted tournament: %s", tid)
        return jsonify({"status": "success", "message": f"Tournament '{tid}' deleted."})
    except Exception as exc:
        logger.error("admin_delete_tournament_api error for %s: %s", tid, exc)
        return jsonify({"status": "error", "message": "Server error."}), 500


@app.route("/admin/tournament/room", methods=["POST"])
def admin_tournament_room_api():
    """Admin: Room ID aur Password set karo — tournament_id se target karo."""
    if not check_admin_token(request):
        return jsonify({"status": "error"}), 401
    data = request.get_json(silent=True) or {}
    tid           = sanitize_text(str(data.get("tournament_id", "") or "").strip(), max_length=60)
    room_id       = sanitize_text(str(data.get("room_id",       "") or "").strip(), max_length=50)
    room_password = sanitize_text(str(data.get("room_password", "") or "").strip(), max_length=50)
    if not tid:
        return jsonify({"status": "error", "message": "tournament_id required."}), 400
    if not room_id or not room_password:
        return jsonify({"status": "error", "message": "room_id aur room_password dono required hain."}), 400
    try:
        res = tournaments_col.update_one(
            {"tournament_id": tid, "active": True},
            {"$set": {"room_id": room_id, "room_password": room_password}},
        )
        if res.matched_count == 0:
            return jsonify({"status": "error", "message": f"Tournament '{tid}' not found."}), 404
        logger.info("Admin set room credentials for %s: room_id=%s", tid, room_id)
        return jsonify({"status": "success", "message": f"Room credentials set for '{tid}'! ID: {room_id}"})
    except Exception as exc:
        logger.error("admin_tournament_room_api error: %s", exc)
        return jsonify({"status": "error", "message": "Server error."}), 500


@app.route("/admin/tournament/status", methods=["POST"])
def admin_tournament_status_api():
    """Admin: tournament ka state update karo — tournament_id se target karo."""
    if not check_admin_token(request):
        return jsonify({"status": "error"}), 401
    data   = request.get_json(silent=True) or {}
    tid    = sanitize_text(str(data.get("tournament_id", "") or "").strip(), max_length=60)
    status = (data.get("status") or "").strip()
    if not tid:
        return jsonify({"status": "error", "message": "tournament_id required."}), 400
    if status not in TOURNAMENT_STATES:
        return jsonify({"status": "error", "message": f"Invalid status. Must be one of: {TOURNAMENT_STATES}"}), 400
    try:
        res = tournaments_col.update_one(
            {"tournament_id": tid, "active": True},
            {"$set": {"status": status, **({"completed_at": datetime.utcnow()} if status == "completed" else {})}},
        )
        if res.matched_count == 0:
            return jsonify({"status": "error", "message": f"Tournament '{tid}' not found."}), 404
        logger.info("Admin updated tournament '%s' status to: %s", tid, status)
        return jsonify({"status": "success", "message": f"Tournament '{tid}' status: {TOURNAMENT_STATE_LABELS[status]}"})
    except Exception as exc:
        logger.error("admin_tournament_status_api error: %s", exc)
        return jsonify({"status": "error", "message": "Server error."}), 500


@app.route("/admin/tournament/winners", methods=["POST"])
def admin_publish_winners_api():
    """Admin: tournament winners publish karo — tournament_id se target karo."""
    if not check_admin_token(request):
        return jsonify({"status": "error"}), 401
    data = request.get_json(silent=True) or {}
    tid  = sanitize_text(str(data.get("tournament_id", "") or "").strip(), max_length=60)
    if not tid:
        return jsonify({"status": "error", "message": "tournament_id required."}), 400
    try:
        t = tournaments_col.find_one({"tournament_id": tid, "active": True}, {"tournament_id": 1})
        if not t:
            return jsonify({"status": "error", "message": f"Tournament '{tid}' not found."}), 404
        winners = data.get("winners", [])
        if not winners or not isinstance(winners, list):
            return jsonify({"status": "error", "message": "winners array required."}), 400

        tournament_winners_col.delete_many({"tournament_id": tid})
        docs = []
        for w in winners[:3]:
            docs.append({
                "tournament_id": tid,
                "rank":          int(w.get("rank", 1)),
                "username":      sanitize_text(w.get("username", "Unknown"), max_length=60),
                "reward":        sanitize_text(w.get("reward", ""), max_length=200),
                "published_at":  datetime.utcnow(),
            })
        if docs:
            tournament_winners_col.insert_many(docs)
        tournaments_col.update_one({"tournament_id": tid}, {"$set": {"status": "completed", "completed_at": datetime.utcnow()}})
        logger.info("Admin published %d winners for tournament %s", len(docs), tid)
        return jsonify({"status": "success", "message": f"{len(docs)} winner(s) published for '{tid}'."})
    except Exception as exc:
        logger.error("admin_publish_winners_api error: %s", exc)
        return jsonify({"status": "error", "message": "Server error."}), 500


@app.route("/admin/tournament/registrations", methods=["GET"])
def admin_tournament_registrations_api():
    """Admin: registered players list — ?tournament_id=<tid> se filter karo."""
    if not check_admin_token(request):
        return jsonify({"status": "error"}), 401
    tid = request.args.get("tournament_id", "").strip()
    if not tid:
        return jsonify({"status": "error", "message": "tournament_id query param required."}), 400
    try:
        regs = list(
            tournament_registrations_col.find(
                {"tournament_id": tid},
                {"_id": 0, "tournament_id": 0},
            ).sort("registered_at", 1)
        )
        for r in regs:
            if isinstance(r.get("registered_at"), datetime):
                r["registered_at"] = _fmt_ist(r["registered_at"])
        return jsonify({"status": "success", "tournament_id": tid, "data": regs, "total": len(regs)})
    except Exception as exc:
        logger.error("admin_tournament_registrations_api error: %s", exc)
        return jsonify({"status": "error", "message": "Server error."}), 500


@app.route("/tournament/<string:tid>/leaderboard", methods=["GET"])
def tournament_leaderboard_api(tid: str):
    """
    Public leaderboard for a tournament.
    Aggregates results from tournament_results_col and returns ranked teams.
    Query params: user_id (optional, for future gating)
    """
    tid = tid.strip()
    if not tid:
        return jsonify({"status": "error", "message": "tournament_id required."}), 400

    try:
        t = tournaments_col.find_one({"tournament_id": tid, "active": True}, {"_id": 0})
        if not t:
            return jsonify({"status": "error", "message": "Tournament not found."}), 404

        t_status      = t.get("status", "coming_soon")
        total_rounds  = int(t.get("total_rounds", 1))
        current_round = int(t.get("current_round", 1))
        is_live       = t_status == "match_live"
        is_completed  = t_status == "completed"
        kill_prize    = max(0, int(t.get("kill_prize", 0) or 0))   # ₹ per kill (Solo etc.), 0 = off

        # Fetch all round results for this tournament
        raw_results = list(
            tournament_results_col.find(
                {"tournament_id": tid},
                {"_id": 0, "tournament_id": 0}
            )
        )

        if not raw_results:
            return jsonify({
                "status":        "success",
                "leaderboard":   [],
                "total_rounds":  total_rounds,
                "current_round": current_round,
                "is_live":       is_live,
                "is_completed":  is_completed,
                "kill_prize":    kill_prize,
            })

        # Aggregate by team_id
        teams: dict = {}
        for r in raw_results:
            team_id   = r.get("team_id", "")
            team_name = r.get("team_name", team_id)
            round_no  = int(r.get("round_no", 1))
            pts       = int(r.get("total_points", 0))
            kills     = int(r.get("kills", 0))
            booyah    = int(r.get("booyah", 0))

            if team_id not in teams:
                teams[team_id] = {
                    "team_id":      team_id,
                    "team_name":    team_name,
                    "total_points": 0,
                    "total_kills":  0,
                    "total_booyah": 0,
                    "rounds":       {},
                }
            teams[team_id]["total_points"] += pts
            teams[team_id]["total_kills"]  += kills
            teams[team_id]["total_booyah"] += booyah
            teams[team_id]["rounds"][round_no] = pts

        # Sort: highest points first, then kills as tiebreaker, then booyah
        for _tm in teams.values():
            _tm["kill_earnings"] = _tm["total_kills"] * kill_prize
        if kill_prize > 0:
            # Per-kill prize wale tournament me kills hi paisa hain — kills se rank
            _sort_key = lambda x: (-x["total_kills"], -x["total_points"], -x["total_booyah"])
        else:
            _sort_key = lambda x: (-x["total_points"], -x["total_kills"], -x["total_booyah"])
        sorted_teams = sorted(teams.values(), key=_sort_key)

        # Assign positions
        leaderboard = []
        for pos, team in enumerate(sorted_teams, start=1):
            team["position"] = pos
            leaderboard.append(team)

        return jsonify({
            "status":        "success",
            "leaderboard":   leaderboard,
            "total_rounds":  total_rounds,
            "current_round": current_round,
            "is_live":       is_live,
            "is_completed":  is_completed,
            "kill_prize":    kill_prize,
        })

    except Exception as exc:
        logger.error("tournament_leaderboard_api error: %s", exc)
        return jsonify({"status": "error", "message": "Server error."}), 500


# ── Admin API: feature lock/unlock ────────────────────────────

@app.route("/admin/set_feature", methods=["POST"])
def admin_set_feature():
    """Admin spin ya mining ko lock/unlock kare."""
    if not check_admin_token(request):
        return jsonify({"status": "error"}), 401
    data    = request.get_json(silent=True) or {}
    feature = (data.get("feature") or "").strip().lower()
    active  = bool(data.get("active", True))
    if feature not in ("spin", "mining", "bomb_box"):
        return jsonify({"status": "error", "message": "feature must be 'spin', 'mining', or 'bomb_box'"}), 400
    field = {"spin": "spin_active", "mining": "mining_active", "bomb_box": "bomb_box_active"}[feature]
    config_col.update_one(
        {"_id": "feature_config"},
        {"$set": {field: active}},
        upsert=True,
    )
    _bust_feature_cache()
    label  = {"spin": "Spin Wheel", "mining": "Coin Mining", "bomb_box": "Bomb Box"}[feature]
    status = "UNLOCKED \u2705" if active else "LOCKED \U0001f512"
    logger.info("Admin set %s → %s", feature, status)
    return jsonify({"status": "success", "message": f"{label} is now {status}"})


# ── Lockable feature names accepted by tournament_lock endpoint ──────────────
_TL_LOCKABLE = frozenset({
    "rewards", "tasks", "spin", "mining", "lottery", "bomb_box", "refer",
})


@app.route("/admin/tournament_lock", methods=["POST"])
def admin_tournament_lock():
    """
    Tournament Lock Mode — admin ek click mein selected features ko lock/unlock kare.

    Request body (JSON):
        active   : bool  — true = lock mode enable, false = disable
        features : list  — (optional) feature names to lock.
                           Valid: rewards, tasks, spin, mining, lottery, bomb_box, refer.
                           Tournament, Leaderboard, Profile are NEVER lockable.
                           Omit to keep the existing feature list unchanged.

    Examples:
        {"active": true,  "features": ["tasks", "spin", "mining", "lottery"]}
        {"active": false}                      # disable, keep feature list as-is
        {"active": true,  "features": []}      # lock mode on but nothing selected
    """
    if not check_admin_token(request):
        return jsonify({"status": "error"}), 401

    data     = request.get_json(silent=True) or {}
    active   = bool(data.get("active", False))
    features = data.get("features")          # None means "don't change the list"

    update_fields: dict = {"tournament_lock_active": active}

    if features is not None:
        if not isinstance(features, list):
            return jsonify({"status": "error", "message": "'features' must be a list"}), 400
        locked_clean = [str(f).strip().lower() for f in features
                        if str(f).strip().lower() in _TL_LOCKABLE]
        update_fields["tournament_lock_features"] = locked_clean

    config_col.update_one(
        {"_id": "feature_config"},
        {"$set": update_fields},
        upsert=True,
    )
    _bust_feature_cache()

    cfg     = get_feature_config()
    status  = "ENABLED 🔒" if active else "DISABLED ✅"
    locked  = cfg.get("tournament_lock_features", [])
    logger.info("Admin tournament lock → %s | features: %s", status, locked)

    return jsonify({
        "status":           "success",
        "message":          f"Tournament Lock Mode {status}",
        "lock_active":      active,
        "locked_features":  locked,
    })


@app.route("/admin/broadcast_photo", methods=["POST"])
def admin_broadcast_photo():
    """Admin: image + caption sabhi users ko bhejo."""
    if not check_admin_token(request):
        return jsonify({"status": "error"}), 401
    data      = request.json or {}
    photo_url = (data.get("photo_url") or "").strip()
    caption   = (data.get("caption") or "").strip()
    if not photo_url:
        return jsonify({"status": "error", "message": "photo_url required"}), 400
    total = users_col.count_documents({})
    Thread(target=_do_broadcast_photo, args=(photo_url, caption), daemon=True).start()
    return jsonify({"status": "success", "message": f"Photo broadcast started for ~{total} users."})



# ============================================================
# REMINDERS — Daily bonus reset + Mining complete
# ============================================================
REMINDER_POLL_SECS  = 60     # DB check interval
REMINDER_BATCH_MAX  = 150    # per loop per type (Telegram flood se bachne ke liye)
REMINDER_SEND_GAP   = 0.06   # seconds between messages


def _reminder_markup(user_id: int):
    m = types.InlineKeyboardMarkup(row_width=1)
    m.add(types.InlineKeyboardButton(
        "\U0001f4b0 Open Cdotern",
        web_app=types.WebAppInfo(f"https://sahdakshsanoj-byte.github.io/Earning-bot/?user_id={user_id}"),
    ))
    return m


def _send_reminder(user_id: int, text: str) -> bool:
    """True = sent. User ne bot block kiya ho to reminders auto-off."""
    try:
        bot.send_message(user_id, text, parse_mode="Markdown",
                         reply_markup=_reminder_markup(user_id), disable_web_page_preview=True)
        return True
    except Exception as exc:
        msg = str(exc).lower()
        if "403" in msg or "blocked" in msg or "deactivated" in msg or "chat not found" in msg:
            try:
                users_col.update_one({"user_id": user_id}, {"$set": {"reminders_off": True}})
            except Exception:
                pass
        else:
            logger.warning("Reminder send failed for %s: %s", user_id, exc)
        return False


def _run_daily_reminders(now: datetime) -> None:
    # 24h poore ho chuke (claim available) par abhi tak 48h se kam (streak zinda) — warna purane
    # users ko spam hoga. daily_reminded_for == last_claim_ts matlab is claim cycle ka reminder ja chuka.
    cutoff_ready = (now - timedelta(hours=24)).isoformat()
    cutoff_old   = (now - timedelta(hours=48)).isoformat()
    q = {
        "last_claim_ts":  {"$gt": cutoff_old, "$lt": cutoff_ready},
        "blocked":        {"$ne": True},
        "reminders_off":  {"$ne": True},
        "$expr":          {"$ne": [{"$ifNull": ["$daily_reminded_for", ""]}, "$last_claim_ts"]},
    }
    for u in users_col.find(q, {"user_id": 1, "last_claim_ts": 1, "streak_day": 1, "_id": 0}).limit(REMINDER_BATCH_MAX):
        uid, ts = u["user_id"], u["last_claim_ts"]
        # Atomic claim — ek hi instance/loop reminder bhejega
        res = users_col.update_one(
            {"user_id": uid, "last_claim_ts": ts, "daily_reminded_for": {"$ne": ts}},
            {"$set": {"daily_reminded_for": ts}},
        )
        if res.modified_count == 0:
            continue
        nxt = (int(u.get("streak_day", 0)) % 30) + 1
        _send_reminder(
            uid,
            "\U0001f381 *Daily Bonus Ready!*\n\n"
            f"Aapka Day {nxt} bonus claim karne ke liye ready hai.\n"
            "Streak toote se pehle claim kar lo! \U0001f525\n\n"
            "_Reminders band karne ke liye /reminders_",
        )
        time.sleep(REMINDER_SEND_GAP)


def _run_mining_reminders(now: datetime) -> None:
    cutoff_done = (now - timedelta(hours=MINING_DURATION_HOURS)).isoformat()
    cutoff_old  = (now - timedelta(hours=24)).isoformat()
    q = {
        "mining_start_time": {"$gt": cutoff_old, "$lt": cutoff_done},   # "" string $gt cutoff_old se chhota hai
        "blocked":           {"$ne": True},
        "reminders_off":     {"$ne": True},
        "$expr":             {"$ne": [{"$ifNull": ["$mining_reminded_for", ""]}, "$mining_start_time"]},
    }
    for u in users_col.find(q, {"user_id": 1, "mining_start_time": 1, "mining_level": 1, "_id": 0}).limit(REMINDER_BATCH_MAX):
        uid, st = u["user_id"], u["mining_start_time"]
        res = users_col.update_one(
            {"user_id": uid, "mining_start_time": st, "mining_reminded_for": {"$ne": st}},
            {"$set": {"mining_reminded_for": st}},
        )
        if res.modified_count == 0:
            continue
        reward = MINING_LEVEL_REWARDS.get(int(u.get("mining_level", 1)), MINING_REWARD)
        _send_reminder(
            uid,
            "⛏️ *Mining Complete!*\n\n"
            f"Aapki mining poori ho gayi — *{reward} \U0001fa99* collect karne ke liye ready hain.\n"
            "App kholo aur Collect dabao!\n\n"
            "_Reminders band karne ke liye /reminders_",
        )
        time.sleep(REMINDER_SEND_GAP)


def reminder_loop() -> None:
    logger.info("Reminder loop started.")
    time.sleep(30)   # startup ke baad thoda ruko
    while True:
        try:
            now = datetime.utcnow()
            _run_daily_reminders(now)
            _run_mining_reminders(now)
        except Exception as exc:
            logger.error("Reminder loop error: %s", exc)
        time.sleep(REMINDER_POLL_SECS)


@bot.message_handler(commands=["reminders"])
def reminders_toggle_command(message):
    """User: /reminders — daily bonus & mining reminders on/off."""
    try:
        uid  = int(message.from_user.id)
        user = users_col.find_one({"user_id": uid}, {"reminders_off": 1})
        if not user:
            return bot.reply_to(message, "Pehle /start dabao.")
        turn_off = not bool(user.get("reminders_off"))
        users_col.update_one({"user_id": uid}, {"$set": {"reminders_off": turn_off}})
        bot.reply_to(
            message,
            "\U0001f515 Reminders *OFF* kar diye. Wapas ON karne ke liye /reminders" if turn_off
            else "\U0001f514 Reminders *ON* — Daily Bonus aur Mining complete par notification milega.",
            parse_mode="Markdown",
        )
    except Exception as exc:
        logger.error("reminders_toggle error: %s", exc)


# ============================================================
# ADD BALANCE (Entry Wallet) — user UPI se pay karke UTR bhejta hai, admin approve karta hai
# ============================================================
DEPOSIT_MIN = 10.0
DEPOSIT_MAX = 30.0


@app.route("/deposit/request", methods=["POST"])
def deposit_request():
    data = request.get_json(silent=True) or {}
    try:
        user_id = int(data.get("user_id", 0))
        amount  = round(float(data.get("amount", 0)), 2)
    except (TypeError, ValueError):
        return jsonify({"status": "error", "message": "Invalid amount."}), 400
    if user_id <= 0 or not math.isfinite(amount):
        return jsonify({"status": "error", "message": "Invalid request."}), 400
    if amount < DEPOSIT_MIN or amount > DEPOSIT_MAX:
        return jsonify({"status": "error", "message": f"Amount must be between ₹{DEPOSIT_MIN:g} and ₹{DEPOSIT_MAX:g}."}), 400
    utr = re.sub(r"\s+", "", str(data.get("utr", ""))).upper()
    if not re.fullmatch(r"[A-Z0-9]{10,25}", utr):
        return jsonify({"status": "error", "message": "Invalid UTR / Transaction ID (it should be a 12-digit number)."}), 400
    if is_rate_limited(f"deposit_{user_id}", 15):
        return jsonify({"status": "error", "message": "Please wait a moment and try again."}), 429
    user = users_col.find_one({"user_id": user_id}, {"blocked": 1, "username": 1, "first_name": 1})
    if not user:
        return jsonify({"status": "error", "message": "User not found."}), 404
    if user.get("blocked"):
        return jsonify({"status": "error", "message": "Account blocked."}), 403
    # Ek time par ek hi pending request (spam rokne ke liye)
    if deposit_requests_col.count_documents({"user_id": user_id, "status": "pending"}) >= 1:
        return jsonify({"status": "error", "message": "You already have a pending request. Please wait until it is approved or rejected."}), 400
    req_id = f"dep_{int(time.time())}_{secrets.token_hex(3)}"
    try:
        deposit_requests_col.insert_one({
            "req_id": req_id, "user_id": user_id, "amount": amount, "utr": utr,
            "status": "pending", "created_at": datetime.utcnow(),
        })
    except pymongo.errors.DuplicateKeyError:
        return jsonify({"status": "error", "message": "This UTR has already been used."}), 400
    except Exception as exc:
        logger.error("deposit insert failed: %s", exc)
        return jsonify({"status": "error", "message": "Server error. Please try again."}), 500
    try:
        kb = types.InlineKeyboardMarkup(row_width=2)
        kb.add(
            types.InlineKeyboardButton("✅ Approve", callback_data=f"dep_ok_{req_id}"),
            types.InlineKeyboardButton("❌ Reject",  callback_data=f"dep_no_{req_id}"),
        )
        bot.send_message(
            ADMIN_ID,
            f"💳 *Add Balance Request*\n\n👤 User: `{user_id}` ({md_safe(user.get('username') or user.get('first_name') or 'N/A')})\n"
            f"💰 Amount: *₹{amount:g}*\n🧾 UTR: `{utr}`\n\nBank/UPI app me ye payment check karke Approve karo.",
            parse_mode="Markdown", reply_markup=kb,
        )
    except Exception as exc:
        logger.warning("deposit admin notify failed: %s", exc)
    return jsonify({"status": "success", "message": "Request sent! Once verified, the amount will be added to your Entry Wallet (10–30 min)."})


@app.route("/deposit/history/<int:user_id>", methods=["GET"])
def deposit_history(user_id):
    rows = []
    for d in deposit_requests_col.find({"user_id": user_id}, {"_id": 0, "amount": 1, "status": 1, "created_at": 1, "utr": 1}).sort("created_at", -1).limit(5):
        rows.append({"amount": d.get("amount", 0), "status": d.get("status", ""), "utr": d.get("utr", ""),
                     "date": _fmt_ist(d.get("created_at"), "%d %b, %I:%M %p") if d.get("created_at") else ""})
    return jsonify({"status": "success", "history": rows})


@bot.callback_query_handler(func=lambda call: (call.data or "").startswith(("dep_ok_", "dep_no_")))
def deposit_decision_callback(call):
    try:
        _deposit_decision_impl(call)
    except Exception as exc:
        logger.error("deposit callback error: %s", exc)
        try:
            bot.answer_callback_query(call.id, "Error — logs check karo.", show_alert=True)
        except Exception:
            pass


def _deposit_decision_impl(call):
    # Pehle turant answer: button ka loading spinner band ho jaye
    if int(call.from_user.id) != ADMIN_ID:
        return bot.answer_callback_query(call.id, "Not allowed.")
    approve = call.data.startswith("dep_ok_")
    req_id  = call.data[7:]
    # Atomic claim: sirf ek baar approve/reject (double-tap par double credit nahi)
    claimed = deposit_requests_col.find_one_and_update(
        {"req_id": req_id, "status": "pending"},
        {"$set": {"status": "approved" if approve else "rejected", "decided_at": datetime.utcnow()}},
        return_document=False,
    )
    if not claimed:
        return bot.answer_callback_query(call.id, "Ye request pehle hi process ho chuki hai.", show_alert=True)
    uid, amount = claimed["user_id"], float(claimed.get("amount", 0))
    if approve:
        res = users_col.update_one({"user_id": uid}, {"$inc": {"entry_wallet": amount}})
        if res.matched_count == 0:
            deposit_requests_col.update_one({"req_id": req_id}, {"$set": {"status": "pending"}})
            return bot.answer_callback_query(call.id, "User DB me nahi mila.", show_alert=True)
        _invalidate_user_cache(uid)
        try:
            bot.send_message(uid, f"✅ *₹{amount:g} added* to your Entry Wallet!\n\nYou can now register for paid tournaments.", parse_mode="Markdown")
        except Exception:
            pass
    else:
        try:
            bot.send_message(uid, f"❌ Your ₹{amount:g} Add Balance request was rejected (payment could not be verified). If this is a mistake, please contact support.")
        except Exception:
            pass
    try:
        bot.edit_message_text(
            f"{'✅ APPROVED' if approve else '❌ REJECTED'} — ₹{amount:g} • user `{uid}` • UTR `{claimed.get('utr','')}`",
            call.message.chat.id, call.message.message_id, parse_mode="Markdown",
        )
    except Exception:
        pass
    bot.answer_callback_query(call.id, "Done")
    logger.info("Deposit %s: req=%s user=%s amount=%s", "approved" if approve else "rejected", req_id, uid, amount)


@bot.message_handler(commands=["deposits"])
def cmd_deposits(message):
    """Admin: pending Add Balance requests ki list (button wale message kho jaye to)."""
    if int(message.from_user.id) != ADMIN_ID:
        return
    rows = list(deposit_requests_col.find({"status": "pending"}).sort("created_at", 1).limit(10))
    if not rows:
        return bot.reply_to(message, "✅ Koi pending Add Balance request nahi.")
    for d in rows:
        kb = types.InlineKeyboardMarkup(row_width=2)
        kb.add(types.InlineKeyboardButton("✅ Approve", callback_data=f"dep_ok_{d['req_id']}"),
               types.InlineKeyboardButton("❌ Reject",  callback_data=f"dep_no_{d['req_id']}"))
        bot.send_message(message.chat.id, f"💳 User `{d['user_id']}` • ₹{d['amount']:g} • UTR `{d['utr']}`", parse_mode="Markdown", reply_markup=kb)


# ============================================================
# BOT COMMANDS
# ============================================================

@bot.message_handler(commands=["start"])
def start(message):
    user_id   = message.from_user.id
    username  = message.from_user.first_name or "User"
    params    = message.text.split()
    deep_link = params[1] if len(params) > 1 else None

    # ── Premium payment deep link: premium_pay_<plan>_<uid>_<txnId> ──
    if deep_link and deep_link.startswith("premium_pay_"):
        try:
            # Format: premium_pay_monthly_123456789_UTR123456789012
            parts_dl  = deep_link.split("_", 4)   # ['premium','pay','plan','uid','txnId']
            plan_key  = parts_dl[2] if len(parts_dl) > 2 else "unknown"
            pay_uid   = parts_dl[3] if len(parts_dl) > 3 else str(user_id)
            txn_id    = parts_dl[4] if len(parts_dl) > 4 else "N/A"

            plan_labels = {"weekly": "Weekly ₹29", "monthly": "Monthly ₹79", "quarterly": "Quarterly ₹199"}
            plan_days   = {"weekly": 7, "monthly": 30, "quarterly": 90}
            plan_label  = plan_labels.get(plan_key, plan_key)
            plan_day    = plan_days.get(plan_key, 30)

            # Notify admin
            admin_text = (
                f"💳 *New Premium Payment Request*\n\n"
                f"👤 User ID: `{pay_uid}`\n"
                f"📛 Name: {username}\n"
                f"📦 Plan: *{plan_label}*\n"
                f"🧾 UTR / Txn ID: `{txn_id}`\n\n"
                f"✅ Verify & activate:\n"
                f"`/setpremium {pay_uid} {plan_day} {plan_key}`\n\n"
                f"❌ To reject: simply ignore or notify user."
            )
            try:
                bot.send_message(ADMIN_ID, admin_text, parse_mode="Markdown")
            except Exception:
                pass

            # Acknowledge user
            bot.send_message(
                user_id,
                f"✅ *Payment request received!*\n\n"
                f"📦 Plan: *{plan_label}*\n"
                f"🧾 UTR ID: `{txn_id}`\n\n"
                f"📸 Please send your payment screenshot below so the admin can verify faster.\n\n"
                f"⏳ Premium will be activated within *10–30 minutes* after verification.",
                parse_mode="Markdown"
            )
            return
        except Exception as e:
            logger.error("premium_pay deep link error: %s", e)

    # ── Normal /start ──
    referrer_id = deep_link if deep_link and not deep_link.startswith("premium") else None
    user          = get_or_create_user(user_id, username, referrer_id)
    current_coins = user.get("coins", 0)
    web_app_url   = f"https://sahdakshsanoj-byte.github.io/Earning-bot/?user_id={user_id}"

    markup = types.InlineKeyboardMarkup(row_width=1)
    markup.add(
        types.InlineKeyboardButton("\U0001f4b0 Open Earning Hub", web_app=types.WebAppInfo(web_app_url))
    )

    bot.send_message(
        user_id,
        f"\U0001f44b *Hello {md_safe(username)}!*\n\n"
        f"\U0001f4b0 Balance: *{current_coins} \U0001fa99*\n\n"
        f"Earn coins daily, complete tasks, and withdraw rewards!\n\n"
        f"Tap the button below to start earning! \U0001f680",
        reply_markup=markup,
        parse_mode="Markdown",
    )



@bot.callback_query_handler(func=lambda call: call.data == "invite_friends")
def invite_friends_callback(call):
    user_id = call.from_user.id
    get_or_create_user(user_id, call.from_user.first_name or "User")
    if send_referral_link(user_id):
        bot.answer_callback_query(call.id, "Referral link sent!")
    else:
        bot.answer_callback_query(call.id, "Unable to send invite. Try again later.", show_alert=True)


@bot.message_handler(commands=["balance"])
def check_balance(message):
    user = users_col.find_one({"user_id": message.from_user.id})
    if user:
        coins = user.get("coins", 0)
        bot.reply_to(
            message,
            f"\U0001f4b0 Your balance: *{coins} \U0001fa99*\n\nKeep earning daily to unlock withdrawal! \U0001f680",
            parse_mode="Markdown",
        )
    else:
        bot.reply_to(message, "Please use /start to register first!")


# ============================================================
# /resetdevice COMMAND
# ============================================================

@bot.message_handler(commands=["resetdevice"])
def reset_device_command(message):
    user_id = message.from_user.id
    parts   = message.text.split()

    # Admin version: /resetdevice <target_user_id>
    if int(user_id) == ADMIN_ID and len(parts) > 1:
        try:
            target_id = int(parts[1])
        except ValueError:
            return bot.reply_to(message, "\u274c Invalid user ID. Usage: /resetdevice <user_id>")

        target_user = users_col.find_one(
            {"user_id": target_id}, {"blocked": 1, "block_reason": 1, "username": 1}
        )
        if not target_user:
            return bot.reply_to(message, f"\u274c User `{target_id}` not found.", parse_mode="Markdown")

        was_blocked = (
            target_user.get("blocked")
            and target_user.get("block_reason") == "duplicate_device_fingerprint"
        )

        users_col.update_one(
            {"user_id": target_id},
            {
                "$unset": {"fingerprint": "", "ip": ""},
                "$set": {
                    "ip_flagged":        False,
                    "fp_flagged":        False,
                    "device_exempt":     True,   # admin ne reset kiya — duplicate-device auto-ban dobara nahi lagega
                    "last_device_reset": datetime.utcnow().isoformat(),
                    **({"blocked": False, "block_reason": "", "blocked_at": ""} if was_blocked else {}),
                },
            },
        )
        _invalidate_user_cache(target_id)

        try:
            if was_blocked:
                bot.send_message(
                    target_id,
                    "\u2705 *Device Reset by Admin*\n\n"
                    "Your fingerprint & IP data has been cleared by the admin.\n"
                    "Your account has been *unblocked*.\n\n"
                    "You can now use the bot on your new device! \U0001f389",
                    parse_mode="Markdown",
                )
            else:
                bot.send_message(
                    target_id,
                    "\U0001f504 *Device Reset by Admin*\n\n"
                    "Your fingerprint & IP data has been cleared.\n"
                    "You can now use the bot on your new device! \U0001f4f1",
                    parse_mode="Markdown",
                )
        except Exception as notify_exc:
            logger.warning("resetdevice: notify user %s failed: %s", target_id, notify_exc)

        uname  = target_user.get("username", "N/A")
        status = "\u2705 Unblocked + Reset" if was_blocked else "\u2705 Reset only"
        bot.reply_to(
            message,
            f"\u2705 *Device Reset Done*\n\nUser: `{target_id}` ({uname})\nStatus: {status}",
            parse_mode="Markdown",
        )
        logger.info("ADMIN reset device for user %s (was_blocked=%s)", target_id, was_blocked)
        return

    # User version: /resetdevice (khud ke liye)
    user = users_col.find_one({"user_id": user_id})
    if not user:
        return bot.reply_to(message, "\u274c Please use /start to register first.")

    last_reset_str = user.get("last_device_reset", "")
    if last_reset_str:
        try:
            last_reset_dt = datetime.fromisoformat(last_reset_str)
            elapsed_sec   = (datetime.utcnow() - last_reset_dt).total_seconds()
            cooldown_sec  = DEVICE_RESET_COOLDOWN_DAYS * 24 * 3600
            if elapsed_sec < cooldown_sec:
                remaining = cooldown_sec - elapsed_sec
                days      = int(remaining // 86400)
                hours     = int((remaining % 86400) // 3600)
                mins      = int((remaining % 3600) // 60)
                time_str  = f"{days}d {hours}h {mins}m" if days > 0 else f"{hours}h {mins}m"
                return bot.reply_to(
                    message,
                    f"\u23f3 *Reset Cooldown Active*\n\n"
                    f"You can reset your device again in: *{time_str}*\n\n"
                    f"If you need urgent help, contact admin: {ADMIN_ID}",
                    parse_mode="Markdown",
                )
        except Exception:
            pass

    was_blocked = user.get("blocked") and user.get("block_reason") == "duplicate_device_fingerprint"
    had_fp_flag = user.get("fp_flagged", False)
    had_ip_flag = user.get("ip_flagged", False)

    update_set = {
        "ip_flagged":        False,
        "fp_flagged":        False,
        "last_device_reset": datetime.utcnow().isoformat(),
    }
    if was_blocked:
        update_set["blocked"]      = False
        update_set["block_reason"] = ""
        update_set["blocked_at"]   = ""

    users_col.update_one(
        {"user_id": user_id},
        {"$unset": {"fingerprint": "", "ip": ""}, "$set": update_set},
    )
    _invalidate_user_cache(user_id)

    try:
        flag_info = []
        if had_fp_flag: flag_info.append("FP flagged")
        if had_ip_flag: flag_info.append("IP flagged")
        if was_blocked: flag_info.append("\U0001f513 Auto-unblocked")
        flag_str = ", ".join(flag_info) if flag_info else "No flags"
        bot.send_message(
            ADMIN_ID,
            f"\U0001f504 *User Device Reset*\n\n"
            f"User: `{user_id}`\n"
            f"Name: {user.get('username', 'N/A')}\n"
            f"Flags cleared: {flag_str}",
            parse_mode="Markdown",
        )
    except Exception as admin_exc:
        logger.warning("resetdevice: admin notify failed: %s", admin_exc)

    logger.info(
        "User %s reset device (was_blocked=%s, fp_flag=%s, ip_flag=%s)",
        user_id, was_blocked, had_fp_flag, had_ip_flag,
    )

    if was_blocked:
        bot.reply_to(
            message,
            "\u2705 *Device Reset Successful!*\n\n"
            "Your old device data has been cleared.\n"
            "Your account has been *unblocked*. \U0001f389\n\n"
            "You can now use the bot normally on your new device!\n\n"
            f"_Note: You can reset again after {DEVICE_RESET_COOLDOWN_DAYS} days._",
            parse_mode="Markdown",
        )
    else:
        bot.reply_to(
            message,
            "\u2705 *Device Reset Successful!*\n\n"
            "Your fingerprint & IP data has been cleared.\n"
            "The bot will recognize your new device on next visit! \U0001f4f1\n\n"
            f"_Note: You can reset again after {DEVICE_RESET_COOLDOWN_DAYS} days._",
            parse_mode="Markdown",
        )


@bot.message_handler(commands=["redeem"])
def redeem_promo_command(message):
    user_id = message.from_user.id
    parts   = message.text.split()
    if len(parts) < 2:
        return bot.reply_to(message, "Usage: /redeem <CODE>\nExample: /redeem WELCOME100")
    code = parts[1].upper()
    user = users_col.find_one({"user_id": user_id}, {"blocked": 1})
    if not user:
        return bot.reply_to(message, "Please use /start to register first.")
    if user.get("blocked"):
        return bot.reply_to(message, "\u26d4 Your account has been blocked.")
    if is_rate_limited(f"promo_{user_id}", 10):
        return bot.reply_to(message, "\u23f3 Please wait a moment before trying again.")
    try:
        promo = promos_col.find_one({"code": code})
        if not promo:
            return bot.reply_to(message, "\u274c Invalid promo code. Please check and try again.")
        if not promo.get("active", True):
            return bot.reply_to(message, "\u274c This promo code has expired or been deactivated.")
        used_by  = promo.get("used_by", [])
        if user_id in used_by:
            return bot.reply_to(message, "\u274c You have already used this promo code.")
        max_uses = promo.get("max_uses", 0)
        if max_uses > 0 and len(used_by) >= max_uses:
            return bot.reply_to(message, "\u274c This promo code has reached its usage limit.")
        coins = promo.get("coins", 0)
        if coins <= 0:
            return bot.reply_to(message, "\u274c Invalid promo code value.")
        # Atomic claim: $addToSet with $ne condition — prevents concurrent double-claims
        claim_result = promos_col.update_one(
            {"code": code, "active": True, "used_by": {"$ne": user_id}},
            {"$addToSet": {"used_by": user_id}},
        )
        if claim_result.modified_count == 0:
            return bot.reply_to(message, "\u274c Promo code already used, expired, or at usage limit.")
        users_col.update_one({"user_id": user_id}, {"$inc": {"coins": coins}})
        logger.info("Promo '%s' redeemed via bot by user %s for %s coins.", code, user_id, coins)
        bot.reply_to(
            message,
            f"\U0001f389 *Promo Code Redeemed!*\n\n*{coins} coins* have been added to your balance! \U0001fa99",
            parse_mode="Markdown",
        )
    except Exception as exc:
        logger.error("redeem_promo_command error for %s: %s", user_id, exc)
        bot.reply_to(message, "\u26a0\ufe0f Server error. Please try again.")


@bot.message_handler(commands=["createpromo"])
def create_promo_command(message):
    if int(message.from_user.id) != ADMIN_ID:
        return
    parts = message.text.split()
    if len(parts) < 3:
        return bot.reply_to(
            message,
            "Usage: /createpromo <CODE> <COINS> [max\\_uses] [silent]\n\n"
            "Examples:\n"
            "`/createpromo WELCOME100 100` \u2014 unlimited uses, *private* (kisi ko nahi dikhega)\n"
            "`/createpromo VIP500 500 50` \u2014 max 50 uses, private\n"
            "`/createpromo OPEN100 100 0 broadcast` \u2014 sab users ko announce hoga",
            parse_mode="Markdown",
        )
    # Default: PRIVATE (broadcast nahi). Sirf 'broadcast' likhne par sab ko announce hoga.
    _last   = parts[-1].lower() if len(parts) >= 4 else ""
    silent  = _last not in {"broadcast", "public", "announce"}
    if _last in {"broadcast", "public", "announce", "silent", "quiet", "nobroadcast", "no"}:
        parts = parts[:-1]
    code = parts[1].upper()
    try:
        coins    = int(parts[2])
        max_uses = int(parts[3]) if len(parts) >= 4 else 0
    except ValueError:
        return bot.reply_to(message, "\u274c Invalid coins or max_uses value. Must be integers.")
    if coins <= 0:
        return bot.reply_to(message, "\u274c Coins must be greater than 0.")
    if max_uses < 0:
        return bot.reply_to(message, "\u274c max_uses must be 0 (unlimited) or a positive number.")
    if not re.match(r"^[A-Z0-9_]{2,30}$", code):
        return bot.reply_to(message, "\u274c Invalid code format. Use only letters, numbers, and underscores (2-30 chars).")
    try:
        existing = promos_col.find_one({"code": code})
        if existing:
            return bot.reply_to(
                message,
                f"\u26a0\ufe0f Code `{code}` already exists!\nCoins: `{existing.get('coins', 0)}`\nUse /deletepromo {code} to remove it first.",
                parse_mode="Markdown",
            )
        promo_doc = {
            "code":       code,
            "coins":      coins,
            "max_uses":   max_uses,
            "used_by":    [],
            "active":     True,
            "created_at": datetime.utcnow().isoformat(),
            "created_by": ADMIN_ID,
        }
        promos_col.insert_one(promo_doc)
        logger.info("Admin created promo '%s' for %s coins (max_uses=%s)", code, coins, max_uses)
        uses_str = f"{max_uses}" if max_uses > 0 else "Unlimited"
        bot.reply_to(
            message,
            f"\u2705 *Promo Code Created!*\n\nCode: `{code}`\nCoins: `{coins}`\nMax Uses: `{uses_str}`\n\n"
            f"Users can redeem with: /redeem {code}\n"
            + ("\U0001f515 Private \u2014 kisi user ko notification nahi gayi. Code khud share karo." if silent else "\U0001f4e2 Broadcasting to all users in background..."),
            parse_mode="Markdown",
        )
        if not silent:
            notice = (
                f"\U0001f389 *New Promo Code Released!*\n\n"
                f"\U0001f3ab Code: `{code}`\n"
                f"\U0001fa99 Reward: *{coins} coins*\n"
                f"\U0001f465 Max Uses: *{uses_str}*\n\n"
                f"Open the Mini App \u2192 Rewards tab \u2192 *Promo Code* section\n"
                f"and enter `{code}` to claim. Hurry, first-come first-served!"
            )
            _spawn_broadcast(notice, admin_chat_id=int(message.chat.id), summary_label=f"Promo: `{code}` ({coins} coins)")
    except Exception as exc:
        logger.error("create_promo_command error: %s", exc)
        bot.reply_to(message, "\u26a0\ufe0f Server error. Please try again.")


@bot.message_handler(commands=["deletepromo"])
def delete_promo_command(message):
    if int(message.from_user.id) != ADMIN_ID:
        return
    parts = message.text.split()
    if len(parts) < 2:
        return bot.reply_to(message, "Usage: /deletepromo <CODE>")
    code = parts[1].upper()
    try:
        result = promos_col.update_one({"code": code}, {"$set": {"active": False}})
        if result.matched_count:
            logger.info("Admin deactivated promo '%s'", code)
            bot.reply_to(message, f"\u2705 Promo code `{code}` has been deactivated.", parse_mode="Markdown")
        else:
            bot.reply_to(message, f"\u274c Promo code `{code}` not found.", parse_mode="Markdown")
    except Exception as exc:
        logger.error("delete_promo_command error: %s", exc)
        bot.reply_to(message, "\u26a0\ufe0f Server error. Please try again.")


@bot.message_handler(commands=["listpromos"])
def list_promos_command(message):
    if int(message.from_user.id) != ADMIN_ID:
        return
    try:
        promos = list(promos_col.find({"active": True}, {"_id": 0, "used_by": 0}))
        if not promos:
            return bot.reply_to(message, "\U0001f4cb No active promo codes found.")
        lines = ["\U0001f3ab *Active Promo Codes*\n"]
        for p in promos:
            uses_str = f"{p.get('max_uses', 0)}" if p.get("max_uses", 0) > 0 else "Unlimited"
            lines.append(f"\u2022 `{p['code']}` \u2014 {p['coins']} coins \u2014 Max: {uses_str}")
        bot.reply_to(message, "\n".join(lines), parse_mode="Markdown")
    except Exception as exc:
        logger.error("list_promos_command error: %s", exc)
        bot.reply_to(message, "\u26a0\ufe0f Server error. Please try again.")


@bot.message_handler(commands=["addpromtask"])
def add_promo_task_command(message):
    if int(message.from_user.id) != ADMIN_ID:
        return
    parts = message.text.split(None, 3)
    if len(parts) < 4:
        return bot.reply_to(
            message,
            "Usage: /addpromtask <task_id> <reward_coins> <title> [| silent]\n"
            "Example: /addpromtask promo_yt1 5 Watch our YouTube video",
        )
    task_id = parts[1].strip()
    try:
        reward = int(parts[2])
    except ValueError:
        return bot.reply_to(message, "Invalid reward amount. Must be an integer.")
    if reward <= 0 or reward > 100000:
        return bot.reply_to(message, "❌ Reward 1 se 100000 coins ke beech hona chahiye.")
    if not re.fullmatch(r"[A-Za-z0-9_\-]{1,40}", task_id):
        return bot.reply_to(message, "❌ task_id me sirf letters, numbers, _ aur - (max 40) allowed hain.")
    title_raw = parts[3].strip()
    silent    = False
    if "|" in title_raw:
        title_part, _, flag = title_raw.rpartition("|")
        if flag.strip().lower() in {"silent", "quiet", "nobroadcast", "no"}:
            silent    = True
            title_raw = title_part.strip()
    title = title_raw
    try:
        existing = promo_tasks_col.find_one({"task_id": task_id})
        if existing:
            if not existing.get("active", True):
                return bot.reply_to(message, f"Task '{task_id}' deactivated hai (purane claims us id se jude hain). Naya task_id use karo, jaise {task_id}_2.")
            return bot.reply_to(message, f"Task '{task_id}' already exists. Use /delpromtask first.")
        promo_tasks_col.insert_one({
            "task_id":    task_id,
            "title":      title,
            "description": "",
            "link":       "",
            "reward":     reward,
            "active":     True,
            "created_at": datetime.utcnow().isoformat(),
        })
        bot.reply_to(
            message,
            f"\u2705 Promo task '{task_id}' added with {reward} coins reward.\n"
            + ("\U0001f515 Silent mode." if silent else "\U0001f4e2 Broadcasting to all users in background..."),
        )
        if not silent:
            notice = (
                f"\U0001f4e2 *New Promotion Task Added!*\n\n"
                f"\U0001f4dd *{title}*\n"
                f"\U0001fa99 Reward: *{reward} coins* (one-time)\n\n"
                f"Open the Mini App \u2192 *Rewards* tab \u2192 *Promotion Tasks* section\n"
                f"and tap *Mark as Done & Claim* to earn!"
            )
            _spawn_broadcast(
                notice,
                admin_chat_id=int(message.chat.id),
                summary_label=f"Promo Task: `{task_id}` ({reward} coins)",
            )
    except Exception as exc:
        logger.error("add_promo_task_command error: %s", exc)
        bot.reply_to(message, "Server error. Please try again.")


@bot.message_handler(commands=["delpromtask"])
def del_promo_task_command(message):
    if int(message.from_user.id) != ADMIN_ID:
        return
    parts = message.text.split()
    if len(parts) < 2:
        return bot.reply_to(message, "Usage: /delpromtask <task_id>")
    task_id = parts[1].strip()
    try:
        result = promo_tasks_col.update_one({"task_id": task_id}, {"$set": {"active": False}})
        if result.matched_count:
            bot.reply_to(message, f"\u2705 Promo task '{task_id}' deactivated.")
        else:
            bot.reply_to(message, f"Task '{task_id}' not found.")
    except Exception as exc:
        logger.error("del_promo_task_command error: %s", exc)
        bot.reply_to(message, "Server error. Please try again.")


@bot.message_handler(commands=["listpromtasks"])
def list_promo_tasks_command(message):
    if int(message.from_user.id) != ADMIN_ID:
        return
    try:
        tasks = list(
            promo_tasks_col.find({"active": True}, {"_id": 0, "task_id": 1, "title": 1, "reward": 1})
        )
        if not tasks:
            return bot.reply_to(message, "No active promotion tasks.")
        lines = ["\U0001f4e2 *Active Promotion Tasks*\n"]
        for t in tasks:
            lines.append(f"\u2022 `{t['task_id']}` \u2014 {t['reward']} coins \u2014 {t['title']}")
        bot.reply_to(message, "\n".join(lines), parse_mode="Markdown")
    except Exception as exc:
        logger.error("list_promo_tasks_command error: %s", exc)
        bot.reply_to(message, "Server error. Please try again.")


@bot.message_handler(commands=["adminpanel"])
def admin_panel_command(message):
    if int(message.from_user.id) != ADMIN_ID:
        return
    text = (
        "\U0001f6e0 *Admin Panel \u2014 All Commands*\n\n"
        "\u2501\u2501\u2501\u2501\u2501\u2501\u2501\u2501\u2501\u2501\u2501\u2501\u2501\u2501\u2501\u2501\u2501\u2501\u2501\u2501\n"
        "\U0001f4ca *Stats & Info*\n"
        "\u2022 /stats \u2014 Bot statistics\n"
        "\u2022 /balance `<user_id>` \u2014 User balance\n"
        "\u2022 /health \u2014 Server CPU/RAM/uptime status\n\n"
        "\u2501\u2501\u2501\u2501\u2501\u2501\u2501\u2501\u2501\u2501\u2501\u2501\u2501\u2501\u2501\u2501\u2501\u2501\u2501\u2501\n"
        "\U0001f4b0 *Coins & Rupees*\n"
        "\u2022 /addcoins `<user_id> <amount>` \u2014 Add coins\n"
        "\u2022 /addrupees `<user_id> <amount>` \u2014 🎟️ *Entry Wallet* me add (sirf tournament fee, withdraw nahi)\n"
        "\u2022 /deposits \u2014 Pending *Add Balance* requests (Approve/Reject buttons)\n"
        "\u2022 /addwinnings `<user_id> <amount>` \u2014 🏆 *Winnings Wallet* me add (UPI withdraw)\n"
        "\u2022 /payprize `<tid> <user_id> <₹>` \u2014 Tournament prize (Winnings Wallet)\n"
        "\u2022 /setentryfee `<tid> <₹> [coins]` \u2014 Tournament entry fee\n"
        "\u2022 /deductrupees `<user_id> <₹> [entry]` \u2022 /rupeebalance `<user_id>`\n"
        "\u2022 /penalty `<user_id> <amount>` \u2014 Deduct coins\n\n"
        "\u2501\u2501\u2501\u2501\u2501\u2501\u2501\u2501\u2501\u2501\u2501\u2501\u2501\u2501\u2501\u2501\u2501\u2501\u2501\u2501\n"
        "\U0001f4b8 *Withdrawals*\n"
        "\u2022 /approve `<user_id>` \u2014 Approve withdrawal\n"
        "\u2022 /reject `<user_id>` \u2014 Reject withdrawal\n\n"
        "\u2501\u2501\u2501\u2501\u2501\u2501\u2501\u2501\u2501\u2501\u2501\u2501\u2501\u2501\u2501\u2501\u2501\u2501\u2501\u2501\n"
        "\U0001f3ab *Promo Codes*\n"
        "\u2022 /createpromo `<code> <coins> <uses>` \u2014 Create promo\n"
        "\u2022 /deletepromo `<code>` \u2014 Delete promo\n"
        "\u2022 /listpromos \u2014 List all promos\n\n"
        "\u2501\u2501\u2501\u2501\u2501\u2501\u2501\u2501\u2501\u2501\u2501\u2501\u2501\u2501\u2501\u2501\u2501\u2501\u2501\u2501\n"
        "\U0001f4e2 *Promotion Tasks*\n"
        "\u2022 /addpromtask `<id> <coins> <title>` \u2014 Add task\n"
        "\u2022 /delpromtask `<id>` \u2014 Delete task\n"
        "\u2022 /listpromtasks \u2014 List all tasks\n\n"
        "\u2501\u2501\u2501\u2501\u2501\u2501\u2501\u2501\u2501\u2501\u2501\u2501\u2501\u2501\u2501\u2501\u2501\u2501\u2501\u2501\n"
        "\u2705 *Task Codes*\n"
        "\u2022 /settask `<task_id> <code>` \u2014 Update task code\n"
        "  IDs: yt1 yt2 yt3 web1 web2 web3 slot3 slot4\n\n"
        "\u2501\u2501\u2501\u2501\u2501\u2501\u2501\u2501\u2501\u2501\u2501\u2501\u2501\u2501\u2501\u2501\u2501\u2501\u2501\u2501\n"
        "\U0001f3b0 *Lottery*\n"
        "\u2022 /setlottery `<price> <prize> [active|inactive]` \u2014 Configure\n"
        "\u2022 /lotterystats \u2014 Today's stats\n"
        "\u2022 /drawlottery \u2014 Lottery draw (sirf manual — auto draw band hai)\n\n"
        "\u2501\u2501\u2501\u2501\u2501\u2501\u2501\u2501\u2501\u2501\u2501\u2501\u2501\u2501\u2501\u2501\u2501\u2501\u2501\u2501\n"
        "\U0001f3a1 *Spin Wheel & Mining*\n"
        "\u2022 /togglespin \u2014 Lock \U0001f512 / Unlock \u2705 Spin Wheel\n"
        "\u2022 /togglemining \u2014 Lock \U0001f512 / Unlock \u2705 Coin Mining\n"
        "\u2022 /togglereferral \u2014 Referral requirement ON/OFF (withdraw gate)\n"
        "\u2022 /featurestatus \u2014 Check all feature lock status\n\n"
        "\u2501\u2501\u2501\u2501\u2501\u2501\u2501\u2501\u2501\u2501\u2501\u2501\u2501\u2501\u2501\u2501\u2501\u2501\u2501\u2501\n"
        "\U0001f512 *Tournament Lock Mode*\n"
        "\u2022 /togglelock \u2014 Lock mode ON \U0001f512 / OFF \u2705\n"
        "\u2022 /lockfeatures `<features...>` \u2014 Kaunse features lock hon\n"
        "  Valid: `rewards` `tasks` `spin` `mining` `lottery` `bomb_box` `refer`\n"
        "  Example: `/lockfeatures tasks spin mining`\n"
        "  Disable all: `/lockfeatures off`\n\n"
        "\u2501\u2501\u2501\u2501\u2501\u2501\u2501\u2501\u2501\u2501\u2501\u2501\u2501\u2501\u2501\u2501\u2501\u2501\u2501\u2501\n"
        "\U0001f6ab *User Management*\n"
        "\u2022 /block `<user_id>` \u2014 Block user\n"
        "\u2022 /unblock `<user_id>` \u2014 Unblock user\n"
        "\u2022 /resetdevice `<user_id>` \u2014 Reset device & auto-unblock\n"
        "\u2022 /listbanned \u2014 List all banned users\n"
        "\u2022 /searchuser `<user_id or @username>` \u2014 Find user info\n\n"
        "\u2501\u2501\u2501\u2501\u2501\u2501\u2501\u2501\u2501\u2501\u2501\u2501\u2501\u2501\u2501\u2501\u2501\u2501\u2501\u2501\n"
        "\U0001f4e3 *Broadcast*\n"
        "\u2022 /broadcast `<message>` \u2014 Send to all users\n"
        "\u2022 /msg `<user_id> <message>` \u2014 Message a user\n\n"
        "\u2501\u2501\u2501\u2501\u2501\u2501\u2501\u2501\u2501\u2501\u2501\u2501\u2501\u2501\u2501\u2501\u2501\u2501\u2501\u2501\n"
        "\U0001f524 *Word Filter (Group)*\n"
        "\u2022 /addcodefilter `<word>` \u2014 Block a word\n"
        "\u2022 /delcodefilter `<word>` \u2014 Unblock a word\n"
        "\u2022 /listcodefilters \u2014 List blocked words\n\n"
        "\u2501\u2501\u2501\u2501\u2501\u2501\u2501\u2501\u2501\u2501\u2501\u2501\u2501\u2501\u2501\u2501\u2501\u2501\u2501\u2501\n"
        "\U0001f3c6 *Tournament*\n"
        "\u2022 /createtournament `Title|Mode|Map|Date|Time|Fee|MaxP|Prize` \u2014 Create\n"
        "\u2022 /listtournaments \u2014 Saare active tournaments + rounds progress\n"
        "\u2022 /tournamentinfo `<id>` \u2014 Tournament details + per-round room info\n"
        "\u2022 /tournamentstatus `<id> <status>` \u2014 Status change karo\n"
        "  Statuses: `coming_soon` \u2022 `registration_open` \u2022 `registration_closed` \u2022 `match_live` \u2022 `completed`\n"
        "\u2022 /setroomid `<id> RoomID | Password` \u2014 Global room (sab rounds) \U0001f511\n"
        "\u2022 /setroundroom `<id> <round_no> RoomID | Password` \u2014 Per-round room \U0001f511\n"
        "\u2022 /roundinfo `<id> <round_no>` \u2014 Specific round ki full details\n"
        "\u2022 /startround `<id>` \u2014 Agla round start karo\n"
        "\u2022 /endround `<id>` \u2014 Current round khatam karo\n"
        "\u2022 /nextround `<id>` \u2014 Next round pe jao\n"
        "\u2022 /finishtournament `<id>` \u2014 Tournament finish karo (24h baad list se hat jata hai)\n"
        "\u2022 /hidetournament `<id>` \u2014 Completed tournament turant list se hatao\n"
        "\u2022 /setkillprize `<id> <₹>` \u2014 Leaderboard par ₹ per kill dikhao\n"
        "\u2022 /tournamentregs `<id>` \u2014 Registered players list\n"
        "\u2022 /setwinners `<id> Nick:Reward | Nick:Reward | Nick:Reward` \u2014 Winners set karo\n"
        "\u2022 /canceltournament `<id>` \u2014 Tournament cancel karo\n"
    )
    bot.reply_to(message, text, parse_mode="Markdown")


@bot.message_handler(commands=["togglespin"])
def toggle_spin_command(message):
    """Admin: /togglespin — Spin Wheel ko lock ya unlock karo."""
    if int(message.from_user.id) != ADMIN_ID:
        return
    try:
        doc = config_col.find_one({"_id": "feature_config"}) or {}
        current = bool(doc.get("spin_active", True))
        new_val = not current
        config_col.update_one(
            {"_id": "feature_config"},
            {"$set": {"spin_active": new_val}},
            upsert=True,
        )
        _bust_feature_cache()
        status = "\u2705 UNLOCKED — Users can now spin!" if new_val else "\U0001f512 LOCKED — Spin Wheel hidden for all users."
        bot.reply_to(
            message,
            f"\U0001f3a1 *Spin Wheel Updated*\n\n{status}",
            parse_mode="Markdown",
        )
        logger.info("Admin toggled spin_active → %s", new_val)
    except Exception as exc:
        logger.error("togglespin error: %s", exc)
        bot.reply_to(message, "Server error. Please try again.")


@bot.message_handler(commands=["togglemining"])
def toggle_mining_command(message):
    """Admin: /togglemining — Coin Mining ko lock ya unlock karo."""
    if int(message.from_user.id) != ADMIN_ID:
        return
    try:
        doc = config_col.find_one({"_id": "feature_config"}) or {}
        current = bool(doc.get("mining_active", True))
        new_val = not current
        config_col.update_one(
            {"_id": "feature_config"},
            {"$set": {"mining_active": new_val}},
            upsert=True,
        )
        _bust_feature_cache()
        status = "\u2705 UNLOCKED — Users can now mine coins!" if new_val else "\U0001f512 LOCKED — Coin Mining hidden for all users."
        bot.reply_to(
            message,
            f"\u26cf\ufe0f *Coin Mining Updated*\n\n{status}",
            parse_mode="Markdown",
        )
        logger.info("Admin toggled mining_active → %s", new_val)
    except Exception as exc:
        logger.error("togglemining error: %s", exc)
        bot.reply_to(message, "Server error. Please try again.")


@bot.message_handler(commands=["togglereferral"])
def toggle_referral_command(message):
    """Admin: /togglereferral — Referral requirement (withdraw gate) lock/unlock.
    LOCKED  = referral requirement OFF → users bina referral withdraw kar sakte hain.
    UNLOCKED = requirement ON → purane referral_count ke hisaab se normal.
    Referral data (count, commission) kabhi touch nahi hota."""
    if int(message.from_user.id) != ADMIN_ID:
        return
    try:
        current = bool(get_feature_config().get("referral_active", REFERRAL_ACTIVE))
        new_val = not current
        config_col.update_one(
            {"_id": "feature_config"},
            {"$set": {"referral_active": new_val}},
            upsert=True,
        )
        _bust_feature_cache()
        if new_val:
            status = ("✅ *Referral ON* — withdrawal ke liye referral required hai "
                      "(purana referral data jaisa tha waisa).")
        else:
            status = ("\U0001f512 *Referral LOCKED* — Refer tab lock, withdrawal card pe "
                      "\"Not Required\" dikhega, users bina referral withdraw kar sakte hain.")
        bot.reply_to(message, f"\U0001f465 *Referral System Updated*\n\n{status}\n\n"
                              f"_App mein ~30 sec mein reflect hoga._", parse_mode="Markdown")
        logger.info("Admin toggled referral_active → %s", new_val)
    except Exception as exc:
        logger.error("togglereferral error: %s", exc)
        bot.reply_to(message, "Server error. Please try again.")


@bot.message_handler(commands=["featurestatus"])
def feature_status_command(message):
    """Admin: /featurestatus — Spin & Mining ka current lock status dekho."""
    if int(message.from_user.id) != ADMIN_ID:
        return
    try:
        cfg = get_feature_config()
        spin_s      = "✅ Unlocked" if cfg.get("spin_active")      else "🔒 Locked"
        mining_s    = "✅ Unlocked" if cfg.get("mining_active")    else "🔒 Locked"
        bomb_s      = "✅ Unlocked" if cfg.get("bomb_box_active")  else "🔒 Locked"
        webtasks_s  = "✅ Unlocked" if cfg.get("web_tasks_active") else "🔒 Locked"
        premium_s   = "✅ Unlocked" if cfg.get("premium_active")   else "🔒 Locked"
        tl_active   = cfg.get("tournament_lock_active", False)
        tl_s        = "🔒 ACTIVE" if tl_active else "✅ Off"
        tl_features = cfg.get("tournament_lock_features", [])
        tl_feat_str = ", ".join(tl_features) if tl_features else "none"
        bot.reply_to(
            message,
            f"🎡 *Feature Status*\n\n"
            f"🎡 Spin Wheel:    {spin_s}\n"
            f"⛏️ Coin Mining:   {mining_s}\n"
            f"💣 Bomb Box:      {bomb_s}\n"
            f"🌐 Web Tasks:     {webtasks_s}\n"
            f"💎 Premium Card:  {premium_s}\n\n"
            f"━━━━━━━━━━━━━━━━━━━━\n"
            f"🏆 *Tournament Lock Mode:* {tl_s}\n"
            f"🔐 Locked features: `{tl_feat_str}`\n\n"
            f"Commands: /togglespin /togglemining /togglebomb /togglewebtasks /togglepremium\n"
            f"Lock cmds: /togglelock · /lockfeatures\n"
            f"Sponsor cmds: /setsponsor slot1 <link> · /setsponsor list · /resetsponsor slot1 · /resetsponsor slot2",
            parse_mode="Markdown",
        )
    except Exception as exc:
        logger.error("featurestatus error: %s", exc)
        bot.reply_to(message, "Server error. Please try again.")


@bot.message_handler(commands=["togglelock"])
def toggle_lock_command(message):
    """Admin: /togglelock — Tournament Lock Mode on/off karo."""
    if int(message.from_user.id) != ADMIN_ID:
        return
    try:
        cfg     = get_feature_config()
        current = bool(cfg.get("tournament_lock_active", False))
        new_val = not current

        config_col.update_one(
            {"_id": "feature_config"},
            {"$set": {"tournament_lock_active": new_val}},
            upsert=True,
        )
        _bust_feature_cache()

        locked   = cfg.get("tournament_lock_features", [])
        feat_str = ", ".join(locked) if locked else "none (use /lockfeatures to set)"

        if new_val:
            status_line = "🔒 *ENABLED* — Selected features are now locked for users."
        else:
            status_line = "✅ *DISABLED* — All features restored to normal."

        bot.reply_to(
            message,
            f"🏆 *Tournament Lock Mode*\n\n"
            f"{status_line}\n\n"
            f"🔐 Locked features: `{feat_str}`\n\n"
            f"_Tip: Use /lockfeatures to change which features get locked._",
            parse_mode="Markdown",
        )
        logger.info("Admin toggled tournament_lock_active → %s", new_val)
    except Exception as exc:
        logger.error("togglelock error: %s", exc)
        bot.reply_to(message, "Server error. Please try again.")


@bot.message_handler(commands=["lockfeatures"])
def lock_features_command(message):
    """Admin: /lockfeatures <features...> — Tournament lock mein kaunse features lock hon.

    Usage:
        /lockfeatures tasks spin mining refer rewards lottery bomb_box
        /lockfeatures tasks spin        ← sirf yeh do lock honge
        /lockfeatures off               ← sab features unlock, lock mode bhi off

    Valid features: rewards, tasks, spin, mining, lottery, bomb_box, refer
    Tournament, Leaderboard, Profile are never lockable.
    """
    if int(message.from_user.id) != ADMIN_ID:
        return
    try:
        parts = message.text.strip().split()[1:]   # command ke baad ke words

        if not parts:
            bot.reply_to(
                message,
                "⚠️ *Usage:*\n"
                "`/lockfeatures tasks spin mining refer`\n"
                "`/lockfeatures off` — sab off kar do\n\n"
                "Valid features:\n"
                "`rewards` `tasks` `spin` `mining` `lottery` `bomb_box` `refer`",
                parse_mode="Markdown",
            )
            return

        # /lockfeatures off — disable lock mode and clear features
        if len(parts) == 1 and parts[0].lower() == "off":
            config_col.update_one(
                {"_id": "feature_config"},
                {"$set": {"tournament_lock_active": False, "tournament_lock_features": []}},
                upsert=True,
            )
            _bust_feature_cache()
            bot.reply_to(
                message,
                "✅ *Tournament Lock Mode OFF*\n\nSab features unlock ho gaye.",
                parse_mode="Markdown",
            )
            return

        # Filter only valid feature names
        valid    = {"rewards", "tasks", "spin", "mining", "lottery", "bomb_box", "refer"}
        selected = [p.strip().lower() for p in parts if p.strip().lower() in valid]
        invalid  = [p.strip() for p in parts if p.strip().lower() not in valid and p.strip().lower() != "off"]

        config_col.update_one(
            {"_id": "feature_config"},
            {"$set": {"tournament_lock_features": selected}},
            upsert=True,
        )
        _bust_feature_cache()

        cfg        = get_feature_config()
        lock_on    = cfg.get("tournament_lock_active", False)
        feat_str   = ", ".join(selected) if selected else "none"
        warn_str   = f"\n⚠️ Unknown features ignored: `{'`, `'.join(invalid)}`" if invalid else ""
        active_str = (
            "🔒 Lock mode is currently *ACTIVE* — these features are locked now."
            if lock_on else
            "ℹ️ Lock mode is *OFF*. Use /togglelock to activate."
        )

        bot.reply_to(
            message,
            f"🏆 *Tournament Lock — Features Updated*\n\n"
            f"🔐 Features set to lock: `{feat_str}`{warn_str}\n\n"
            f"{active_str}",
            parse_mode="Markdown",
        )
        logger.info("Admin set tournament_lock_features → %s", selected)
    except Exception as exc:
        logger.error("lockfeatures error: %s", exc)
        bot.reply_to(message, "Server error. Please try again.")


@bot.message_handler(commands=["stats"])
def get_stats(message):
    if int(message.from_user.id) != ADMIN_ID:
        return

    try:
        # ── User counts ──
        total_users   = users_col.count_documents({})
        today_joined  = users_col.count_documents({"joined": str(date.today())})
        banned_users  = users_col.count_documents({"blocked": True})
        active_today  = users_col.count_documents({"last_active": str(date.today())})

        # ── Coins currently held by all users ──
        coins_agg = list(users_col.aggregate([
            {"$group": {"_id": None, "total": {"$sum": {"$ifNull": ["$coins", 0]}}}}
        ]))
        coins_in_wallets = int(coins_agg[0]["total"]) if coins_agg else 0

        # ── Coins paid out via approved withdrawals ──
        wd_agg = list(withdrawals_col.aggregate([
            {"$match": {"status": "Approved \u2705"}},
            {"$group": {"_id": None, "total": {"$sum": {
                "$ifNull": ["$coins", {"$ifNull": ["$amount", 0]}]
            }}}}
        ]))
        coins_paid_out = int(wd_agg[0]["total"]) if wd_agg else 0

        # ── Total coins ever generated = held + paid out ──
        total_coins_generated = coins_in_wallets + coins_paid_out

        # ── Withdrawal counts ──
        pending_wd  = withdrawals_col.count_documents({"status": "Pending \u23f3"})
        approved_wd = withdrawals_col.count_documents({"status": "Approved \u2705"})
        rejected_wd = withdrawals_col.count_documents({"status": "Rejected \u274c"})

        # ── Top earner ──
        top = users_col.find_one(
            {"blocked": {"$ne": True}},
            {"username": 1, "first_name": 1, "coins": 1},
            sort=[("coins", -1)]
        )
        top_name  = top.get("username") or top.get("first_name") or "Unknown" if top else "—"
        top_coins = top.get("coins", 0) if top else 0

        # BUG FIX: top_name is a raw Telegram username/first_name straight from
        # the DB, inserted into a Markdown-formatted message unescaped. Telegram
        # usernames commonly contain "_" (italic marker in Markdown) — an
        # unbalanced one makes Telegram's API reject the whole message with a
        # "can't parse entities" error. That error was thrown by bot.reply_to()
        # OUTSIDE this try/except (see below), so it was never caught — /stats
        # just silently did nothing while every other admin command (which
        # never inserts raw user text into Markdown) worked fine.
        for ch in ("_", "*", "`", "["):
            top_name = top_name.replace(ch, "\\" + ch)

        text = (
            "\U0001f4ca *Cdotern — Full Stats*\n"
            "\n"
            "\U0001f465 *Users*\n"
            f"  Total: `{total_users:,}`\n"
            f"  Today Joined: `{today_joined:,}`\n"
            f"  Active Today: `{active_today:,}`\n"
            f"  Banned: `{banned_users}`\n"
            "\n"
            "\U0001fa99 *Coins*\n"
            f"  Total Generated: `{total_coins_generated:,}` \U0001fa99\n"
            f"  In Wallets: `{coins_in_wallets:,}` \U0001fa99\n"
            f"  Paid Out: `{coins_paid_out:,}` \U0001fa99\n"
            "\n"
            "\U0001f4b8 *Withdrawals*\n"
            f"  Pending: `{pending_wd}`\n"
            f"  Approved: `{approved_wd}`\n"
            f"  Rejected: `{rejected_wd}`\n"
            "\n"
            "\U0001f3c6 *Top Earner*\n"
            f"  {top_name}: `{top_coins:,}` \U0001fa99"
        )

    except Exception as exc:
        logger.error("get_stats error: %s", exc)
        text = "\u26a0\ufe0f Error fetching stats. Check logs."

    # BUG FIX: send itself is now guarded too — if Markdown parsing ever fails
    # again for any reason, fall back to a plain-text reply instead of the
    # exception silently vanishing into telebot's internal handler with no
    # reply sent at all.
    try:
        bot.reply_to(message, text, parse_mode="Markdown")
    except Exception as exc:
        logger.error("get_stats send error: %s", exc)
        bot.reply_to(message, re.sub(r"[*_`\[\\]", "", text))


@bot.message_handler(commands=["monetag"])
def cmd_monetag_stats(message):
    if int(message.from_user.id) != ADMIN_ID:
        return

    today_str = str(date.today())
    lines = ["\U0001f4b0 *Monetag Earning Stats*\n"]

    # ── Part 1: Internal ad stats from MongoDB ──
    try:
        # Total ads watched today across all users
        agg_today = list(users_col.aggregate([
            {"$match": {"ads_date": today_str}},
            {"$group": {"_id": None,
                        "total_ads": {"$sum": {"$ifNull": ["$ads_today", 0]}},
                        "users":     {"$sum": 1}}}
        ]))
        ads_today_total = int(agg_today[0]["total_ads"]) if agg_today else 0
        active_ad_users = int(agg_today[0]["users"])     if agg_today else 0

        total_users_ever = users_col.count_documents({})

        lines.append("\U0001f4ca *Internal Tracker (MongoDB)*")
        lines.append(f"  Ads Watched Today: `{ads_today_total:,}`")
        lines.append(f"  Users Who Watched Ads Today: `{active_ad_users}`")
        lines.append(f"  Max Possible Today: `{total_users_ever * MAX_ADS_PER_DAY:,}` ({total_users_ever}u × {MAX_ADS_PER_DAY})")
        lines.append(f"  Fill Rate: `{round(ads_today_total / max(total_users_ever * MAX_ADS_PER_DAY, 1) * 100, 1)}%`")
        lines.append("")
    except Exception as e:
        logger.error("monetag internal stats error: %s", e)
        lines.append("  ⚠️ Internal stats error")
        lines.append("")

    # ── Part 2: Monetag Publisher API ──
    if not MONETAG_API_TOKEN:
        lines.append("\U0001f512 *Monetag API*")
        lines.append("  Not configured\\.")
        lines.append("  Set `MONETAG_API_TOKEN` env var on Render\\.")
        lines.append("  Get token: Monetag Dashboard → API → Publisher Token")
    else:
        try:
            api_url = "https://api.monetag.com/api/pub/statistic/list/"
            headers = {
                "Authorization": f"Bearer {MONETAG_API_TOKEN}",
                "Content-Type":  "application/json",
            }
            # Fetch last 7 days
            payload = {
                "from_date": str(date.fromordinal(date.today().toordinal() - 6)),
                "to_date":   today_str,
            }
            resp = req_lib.post(api_url, json=payload, headers=headers, timeout=10)

            if resp.status_code == 200:
                data = resp.json()
                rows = data.get("data") or data.get("results") or (data if isinstance(data, list) else [])

                total_impr   = sum(int(r.get("impressions", 0))   for r in rows)
                total_clicks = sum(int(r.get("clicks", 0))        for r in rows)
                total_rev    = sum(float(r.get("revenue", 0))     for r in rows)
                avg_cpm      = (total_rev / max(total_impr, 1)) * 1000

                # Today's row if available
                today_row  = next((r for r in rows if r.get("date") == today_str), None)
                today_rev  = float(today_row.get("revenue", 0))    if today_row else 0.0
                today_impr = int(today_row.get("impressions", 0))  if today_row else 0

                lines.append("\U0001f7e2 *Monetag API (Live)*")
                lines.append(f"  📅 Today Revenue: `${today_rev:.4f}`")
                lines.append(f"  📅 Today Impressions: `{today_impr:,}`")
                lines.append(f"  📆 Last 7 Days Revenue: `${total_rev:.4f}`")
                lines.append(f"  📆 Last 7 Days Impressions: `{total_impr:,}`")
                lines.append(f"  📆 Last 7 Days Clicks: `{total_clicks:,}`")
                lines.append(f"  📊 Avg CPM: `${avg_cpm:.3f}`")

            elif resp.status_code == 401:
                lines.append("  ❌ Monetag API: Invalid token\\. Check `MONETAG_API_TOKEN`\\.")
            else:
                lines.append(f"  ⚠️ Monetag API error: HTTP {resp.status_code}")

        except req_lib.exceptions.Timeout:
            lines.append("  ⚠️ Monetag API timeout\\. Try again\\.")
        except Exception as e:
            logger.error("monetag api error: %s", e)
            lines.append(f"  ⚠️ Monetag API error: {type(e).__name__}")

    lines.append("")
    lines.append("_Use /stats for full user & coin stats_")

    bot.reply_to(message, "\n".join(lines), parse_mode="Markdown")


# ============================================================
# 💣 BOMB BOX CHALLENGE — Helper
# ============================================================

def _make_box_layout() -> list:
    """Shuffle 3 rewards + 1 bomb into 4 boxes."""
    boxes = [{"type": "reward", "value": v} for v in BOMB_BOX_REWARDS]
    boxes.append({"type": "bomb", "value": 0})
    random.shuffle(boxes)
    return boxes


# ============================================================
# 💣 /togglebomb — Admin command (lock/unlock Bomb Box)
# ============================================================

@bot.message_handler(commands=["togglebomb"])
def toggle_bomb_box(message):
    if int(message.from_user.id) != ADMIN_ID:
        return
    try:
        cfg = config_col.find_one({"_id": "feature_config"}) or {}
        current = bool(cfg.get("bomb_box_active", True))
        new_val = not current
        config_col.update_one(
            {"_id": "feature_config"},
            {"$set": {"bomb_box_active": new_val}},
            upsert=True,
        )
        _bust_feature_cache()
        status = "🟢 *ACTIVE*" if new_val else "🔴 *LOCKED*"
        bot.reply_to(
            message,
            f"💣 Bomb Box Challenge is now {status}\n\n"
            f"Toggle again with /togglebomb",
            parse_mode="Markdown",
        )
    except Exception as exc:
        logger.error("togglebomb error: %s", exc)
        bot.reply_to(message, "⚠️ Error toggling Bomb Box. Check logs.")



# ============================================================
# 📸 /broadcastphoto — Admin: image ke saath broadcast
# ============================================================

@bot.message_handler(commands=["broadcastphoto"])
def cmd_broadcast_photo(message):
    """Admin: /broadcastphoto <image_url> | <caption>
    Example: /broadcastphoto https://i.imgur.com/xyz.jpg | 🎉 Special Event aaya hai!
    """
    if int(message.from_user.id) != ADMIN_ID:
        return
    text  = message.text or ""
    parts = text.split(None, 1)
    if len(parts) < 2 or "|" not in parts[1]:
        return bot.reply_to(
            message,
            "📋 *Usage:*\n`/broadcastphoto <image_url> | <caption>`\n\nExample:\n`/broadcastphoto https://i.imgur.com/xyz.jpg | 🎉 Special event!`",
            parse_mode="Markdown",
        )
    photo_url, caption = parts[1].split("|", 1)
    photo_url = photo_url.strip()
    caption   = caption.strip()
    if not photo_url.startswith("http"):
        return bot.reply_to(message, "❌ Valid image URL chahiye (http/https se shuru hona chahiye).")
    total = users_col.count_documents({})
    Thread(target=_do_broadcast_photo, args=(photo_url, caption), daemon=True).start()
    bot.reply_to(
        message,
        f"📸 *Photo broadcast started!*\n👥 Sending to ~{total} users...",
        parse_mode="Markdown",
    )

# ============================================================
# 🌐 /togglewebtasks — Admin command (lock/unlock Web Tasks)
# ============================================================

@bot.message_handler(commands=["togglewebtasks"])
def toggle_web_tasks(message):
    if int(message.from_user.id) != ADMIN_ID:
        return
    try:
        cfg     = config_col.find_one({"_id": "feature_config"}) or {}
        current = bool(cfg.get("web_tasks_active", True))
        new_val = not current
        config_col.update_one(
            {"_id": "feature_config"},
            {"$set": {"web_tasks_active": new_val}},
            upsert=True,
        )
        _bust_feature_cache()
        status = "🟢 *ACTIVE*" if new_val else "🔴 *LOCKED*"
        bot.reply_to(
            message,
            f"🌐 Web Tasks are now {status}\n\nToggle again with /togglewebtasks",
            parse_mode="Markdown",
        )
    except Exception as exc:
        logger.error("togglewebtasks error: %s", exc)
        bot.reply_to(message, "⚠️ Error toggling Web Tasks. Check logs.")


# ============================================================
# 🔄 /resetsponsor — Admin command (reset a sponsor slot claim
#     for everyone, so it becomes claimable again)
# ============================================================
# Usage:
#   /resetsponsor slot1        — reset slot1 for ALL users
#   /resetsponsor slot2 12345  — reset slot2 for a single user_id only
# Note: only slot1/slot2 (type "channel" in config.js) use this
# channel_claims-based storage. slot3/slot4 (type "verify") are tracked
# in task_completions instead and aren't covered by this command.

@bot.message_handler(commands=["setsponsor"])
def set_sponsor_command(message):
    """/setsponsor <slot1|slot2> <link>  — server ka trusted sponsor link (config.js wale link jaisa hi daalo)
    /setsponsor list  — saare set links dekho"""
    if int(message.from_user.id) != ADMIN_ID:
        return
    parts = (message.text or "").split()[1:]
    try:
        doc = config_col.find_one({"_id": "sponsor_links"}) or {}
        links = doc.get("links") or {}
        if parts and parts[0].lower() == "list":
            if not links:
                return bot.reply_to(message, "Koi sponsor link set nahi hai.")
            return bot.reply_to(message, "🔗 Sponsor links:\n" + "\n".join(f"{k}: {v}" for k, v in links.items()), disable_web_page_preview=True)
        if len(parts) < 2 or parts[0].lower() not in ("slot1", "slot2") or not re.match(r"^https?://\S+$", parts[1]):
            return bot.reply_to(
                message,
                "⚠️ Usage:\n/setsponsor slot1 https://t.me/channel\n/setsponsor list\n\n"
                "Link wahi hona chahiye jo config.js ke SPONSORS me hai. Link badalne par users dobara claim kar payenge (6 ghante gap).",
                disable_web_page_preview=True,
            )
        config_col.update_one({"_id": "sponsor_links"}, {"$set": {f"links.{parts[0].lower()}": parts[1]}}, upsert=True)
        bot.reply_to(message, f"✅ {parts[0].lower()} link set: {parts[1]}", disable_web_page_preview=True)
    except Exception as exc:
        logger.error("setsponsor error: %s", exc)
        bot.reply_to(message, "⚠️ Error. Check logs.")


@bot.message_handler(commands=["resetsponsor"])
def reset_sponsor_command(message):
    if int(message.from_user.id) != ADMIN_ID:
        return
    try:
        parts = message.text.strip().split()[1:]
        if not parts or parts[0].lower() not in ("slot1", "slot2"):
            bot.reply_to(
                message,
                "⚠️ *Usage:*\n"
                "`/resetsponsor slot1` — reset for ALL users\n"
                "`/resetsponsor slot1 123456789` — reset for one user only\n\n"
                "_(Only slot1/slot2 supported — slot3/slot4 use a different system.)_",
                parse_mode="Markdown",
            )
            return

        slot_id = parts[0].lower()

        if len(parts) >= 2:
            try:
                target_user_id = int(parts[1])
            except ValueError:
                bot.reply_to(message, "⚠️ Invalid user ID.")
                return
            result = users_col.update_one(
                {"user_id": target_user_id},
                {"$unset": {f"channel_claims.{slot_id}": ""}},
            )
            if result.matched_count:
                bot.reply_to(
                    message,
                    f"✅ {slot_id} reset for user `{target_user_id}`. They can claim it again now.",
                    parse_mode="Markdown",
                )
            else:
                bot.reply_to(message, "⚠️ User not found.")
        else:
            result = users_col.update_many(
                {f"channel_claims.{slot_id}": {"$exists": True}},
                {"$unset": {f"channel_claims.{slot_id}": ""}},
            )
            bot.reply_to(
                message,
                f"✅ *{slot_id} reset for everyone!*\n\n"
                f"👥 Affected users: {result.modified_count}\n\n"
                f"Sab users ab is slot ko dobara claim kar sakte hain.",
                parse_mode="Markdown",
            )
        logger.info("Admin reset sponsor claim: %s (%s)", slot_id, message.text)
    except Exception as exc:
        logger.error("resetsponsor error: %s", exc)
        bot.reply_to(message, "⚠️ Error resetting sponsor slot. Check logs.")


# ============================================================
# 💎 /togglepremium — Admin command (lock/unlock Premium Card)
# ============================================================

@bot.message_handler(commands=["togglepremium"])
def toggle_premium_card(message):
    if int(message.from_user.id) != ADMIN_ID:
        return
    try:
        cfg     = config_col.find_one({"_id": "feature_config"}) or {}
        current = bool(cfg.get("premium_active", True))
        new_val = not current
        config_col.update_one(
            {"_id": "feature_config"},
            {"$set": {"premium_active": new_val}},
            upsert=True,
        )
        _bust_feature_cache()
        status = "🟢 *ACTIVE*" if new_val else "🔴 *LOCKED*"
        bot.reply_to(
            message,
            f"💎 Premium Card is now {status}\n\nToggle again with /togglepremium",
            parse_mode="Markdown",
        )
    except Exception as exc:
        logger.error("togglepremium error: %s", exc)
        bot.reply_to(message, "⚠️ Error toggling Premium Card. Check logs.")


@bot.message_handler(commands=["health"])
def server_health(message):
    if int(message.from_user.id) != ADMIN_ID:
        return
    try:
        cpu_pct    = psutil.cpu_percent(interval=0.5)
        mem        = psutil.virtual_memory()
        disk       = psutil.disk_usage("/")
        uptime_sec = int(time.time() - _SERVER_START_TIME)
        h, rem     = divmod(uptime_sec, 3600)
        m, s       = divmod(rem, 60)

        def bar(pct, length=10):
            filled = round(pct / 100 * length)
            return "\u2588" * filled + "\u2591" * (length - filled)

        def status_emoji(pct):
            if pct < 60: return "\U0001f7e2"
            if pct < 85: return "\U0001f7e1"
            return "\U0001f534"

        text = (
            "\U0001f5a5\ufe0f *Server Health*\n\n"
            f"\u23f1\ufe0f *Uptime:* `{h}h {m}m {s}s`\n\n"
            f"{status_emoji(cpu_pct)} *CPU:* `{cpu_pct:.1f}%`\n`{bar(cpu_pct)}`\n\n"
            f"{status_emoji(mem.percent)} *Memory:* `{mem.percent:.1f}%` "
            f"(`{mem.used//1024//1024} MB / {mem.total//1024//1024} MB`)\n`{bar(mem.percent)}`\n\n"
            f"{status_emoji(disk.percent)} *Disk:* `{disk.percent:.1f}%` "
            f"(`{disk.used//1024//1024//1024:.1f} GB / {disk.total//1024//1024//1024:.1f} GB`)\n`{bar(disk.percent)}`\n\n"
            "\U0001f7e2 *Flask:* Running\n\U0001f7e2 *Bot:* Online"
        )
        bot.reply_to(message, text, parse_mode="Markdown")
    except Exception as exc:
        logger.error("health command error: %s", exc)
        bot.reply_to(message, "❌ Health check failed. Check server logs.")


@bot.message_handler(commands=["server_stats"])
def server_stats_cmd(message):
    """Show in-memory cache sizes + DB pool + CPU/RAM summary."""
    if int(message.from_user.id) != ADMIN_ID:
        return
    try:
        cs   = _cache_stats()
        cpu  = psutil.cpu_percent(interval=0.5)
        mem  = psutil.virtual_memory()
        pool = client.options.pool_options.max_pool_size

        def sig(pct):
            if pct < 60: return "\U0001f7e2"
            if pct < 85: return "\U0001f7e1"
            return "\U0001f534"

        text = (
            "\u26a1 *Server Performance Stats*\n\n"
            "\U0001f5c3\ufe0f *In-Memory Cache*\n"
            f"  \U0001f464 User cache: `{cs['user_cache_live']}/{cs['user_cache_total']}` live entries (TTL {USER_CACHE_TTL}s)\n"
            f"  \U0001f451 Premium cache: `{cs['premium_live']}` entries (TTL {PREMIUM_CACHE_TTL}s)\n"
            f"  \U0001f91d Referral cache: `{cs['referral_live']}` entries (TTL {REFERRAL_CACHE_TTL}s)\n"
            f"  \u23f3 Rate-limit keys: `{cs['rate_keys']}`\n\n"
            "\U0001f5c2\ufe0f *MongoDB*\n"
            f"  Max pool size: `{pool}`\n\n"
            f"{sig(cpu)} *CPU:* `{cpu:.1f}%`\n"
            f"{sig(mem.percent)} *RAM:* `{mem.percent:.1f}%` "
            f"(`{mem.used//1024//1024} MB / {mem.total//1024//1024} MB`)\n\n"
            "Use /cache\\_clear to flush all caches\n"
            "Use /health for full server health"
        )
        bot.reply_to(message, text, parse_mode="Markdown")
    except Exception as exc:
        logger.error("server_stats command error: %s", exc)
        bot.reply_to(message, "❌ Stats unavailable. Check server logs.")


@bot.message_handler(commands=["cache_clear"])
def cache_clear_cmd(message):
    """Flush all in-memory caches immediately."""
    if int(message.from_user.id) != ADMIN_ID:
        return
    try:
        _clear_all_caches()
        bot.reply_to(
            message,
            "\u2705 *Cache Cleared!*\n\n"
            "All in-memory caches flushed:\n"
            "\U0001f464 User data cache\n"
            "\U0001f451 Premium cache\n"
            "\U0001f91d Referral cache\n"
            "\u2699\ufe0f Feature config cache\n\n"
            "Next requests will fetch fresh data from MongoDB.",
            parse_mode="Markdown",
        )
    except Exception as exc:
        logger.error("cache_clear command error: %s", exc)
        bot.reply_to(message, "❌ Cache clear failed. Check server logs.")


@bot.message_handler(commands=["approve"])
def approve_withdrawal(message):
    if int(message.from_user.id) != ADMIN_ID:
        return
    parts = message.text.split()
    if len(parts) < 2:
        return bot.reply_to(message, "Usage: /approve <user_id>")
    try:
        target_id = int(parts[1])
    except ValueError:
        return bot.reply_to(message, "Invalid user ID.")
    result = withdrawals_col.update_one(
        {"user_id": target_id, "status": "Pending \u23f3"},
        {"$set": {"status": "Approved \u2705"}},
    )
    if result.modified_count:
        try:
            bot.send_message(
                target_id,
                "\U0001f389 *Your withdrawal has been approved!* Payment is being processed. \u2705",
                parse_mode="Markdown",
            )
        except Exception as notify_exc:
            logger.warning("Notify failed for approved user %s: %s", target_id, notify_exc)
        bot.reply_to(message, f"\u2705 User {target_id} withdrawal approved!")
    else:
        bot.reply_to(message, "No pending withdrawal found.")


@bot.message_handler(commands=["reject"])
def reject_withdrawal(message):
    if int(message.from_user.id) != ADMIN_ID:
        return
    parts = message.text.split()
    if len(parts) < 2:
        return bot.reply_to(message, "Usage: /reject <user_id>")
    try:
        target_id = int(parts[1])
    except ValueError:
        return bot.reply_to(message, "Invalid user ID.")
    withdraw = withdrawals_col.find_one_and_update(
        {"user_id": target_id, "status": "Pending \u23f3"},
        {"$set": {"status": "Rejected \u274c"}},
    )
    if withdraw:
        _amt = int(withdraw.get("amount", withdraw.get("coins", 0)))
        users_col.update_one({"user_id": target_id}, {"$inc": {"coins": _amt}})
        _invalidate_user_cache(target_id)
        try:
            bot.send_message(
                target_id,
                f"\u274c Your withdrawal was rejected. {_amt} coins have been refunded.",
            )
        except Exception as notify_exc:
            logger.warning("Notify failed for rejected user %s: %s", target_id, notify_exc)
        bot.reply_to(message, f"\u274c User {target_id} rejected. Coins refunded.")
    else:
        bot.reply_to(message, "No pending withdrawal found.")


@bot.message_handler(commands=["addcoins"])
def add_coins(message):
    if int(message.from_user.id) != ADMIN_ID:
        return
    parts = message.text.split()
    if len(parts) < 3:
        return bot.reply_to(message, "Usage: /addcoins <user_id> <amount>")
    try:
        target_id = int(parts[1])
        amount    = int(parts[2])
    except ValueError:
        return bot.reply_to(message, "Invalid user ID or amount.")
    if amount <= 0:
        return bot.reply_to(message, "❌ Amount positive hona chahiye.")
    try:
        _res = users_col.update_one({"user_id": target_id}, {"$inc": {"coins": amount}})
        if _res.matched_count == 0:
            return bot.reply_to(message, f"❌ User {target_id} database me nahi mila.")
        _invalidate_user_cache(target_id)
    except Exception as exc:
        logger.error("addcoins DB error for %s: %s", target_id, exc)
        return bot.reply_to(message, "❌ DB error. Coins not updated. Check logs.")
    try:
        bot.send_message(target_id, f"\U0001f381 Admin has gifted you *{amount} coins*!", parse_mode="Markdown")
    except Exception as notify_exc:
        logger.warning("Notify failed for addcoins %s: %s", target_id, notify_exc)
    bot.reply_to(message, f"\u2705 {amount} coins added to user {target_id}")


@bot.message_handler(commands=["broadcast"])
def broadcast(message):
    if int(message.from_user.id) != ADMIN_ID:
        return
    msg_text = message.text.replace("/broadcast ", "", 1)
    if not msg_text or msg_text == "/broadcast":
        return bot.reply_to(
            message,
            "Usage: `/broadcast <message>`\n\n"
            "📷 Photo ke saath bhejni ho to: photo attach karo aur uski "
            "*caption* mein `/broadcast <message>` likho.",
            parse_mode="Markdown",
        )
    all_users = list(users_col.find({}, {"user_id": 1}))
    sent = failed = 0
    for u in all_users:
        try:
            try:
                bot.send_message(u["user_id"], msg_text, parse_mode="Markdown")
            except Exception as _md_exc:
                if "can't parse" in str(_md_exc).lower():
                    bot.send_message(u["user_id"], msg_text)      # Markdown toota to plain text bhejo
                else:
                    raise
            sent += 1
        except Exception as _exc:
            failed += 1
            _m = re.search(r"retry after (\d+)", str(_exc))
            if _m:
                time.sleep(min(int(_m.group(1)) + 1, 30))        # Telegram flood limit
        time.sleep(0.05)
    bot.reply_to(message, f"\U0001f4e2 Sent: {sent} | Failed: {failed}")


@bot.message_handler(content_types=["photo"], func=lambda m: (m.caption or "").strip().startswith("/broadcast"))
def broadcast_photo(message):
    """Admin: photo bhejo caption mein '/broadcast <message>' likh ke — sabko
    wahi photo (aur caption ka baaki text) bhej diya jaayega."""
    if int(message.from_user.id) != ADMIN_ID:
        return
    caption  = (message.caption or "").strip()
    msg_text = caption[len("/broadcast"):].strip()  # caption ke baad ka text — empty ho sakta hai
    file_id  = message.photo[-1].file_id  # highest resolution

    all_users = list(users_col.find({}, {"user_id": 1}))
    sent = failed = 0
    for u in all_users:
        try:
            bot.send_photo(
                u["user_id"],
                file_id,
                caption=msg_text or None,
                parse_mode="Markdown" if msg_text else None,
            )
            sent += 1
            time.sleep(0.05)
        except Exception:
            failed += 1
    bot.reply_to(message, f"\U0001f4e2\U0001f4f7 Photo broadcast sent: {sent} | Failed: {failed}")


@bot.message_handler(commands=["msg"])
def send_personal_message_cmd(message):
    if int(message.from_user.id) != ADMIN_ID:
        return
    parts = message.text.split(None, 2)
    if len(parts) < 3:
        return bot.reply_to(message, "Usage: /msg <user_id> <message text>")
    try:
        target_id = int(parts[1])
    except ValueError:
        return bot.reply_to(message, "\u274c Invalid User ID.")
    text = parts[2].strip()
    if not text:
        return bot.reply_to(message, "\u274c Message text cannot be empty.")
    try:
        bot.send_message(
            target_id,
            f"\U0001f4e9 *Message from Admin:*\n\n{text}",
            parse_mode="Markdown",
        )
        bot.reply_to(message, f"\u2705 Message sent to User {target_id}!")
        logger.info("Admin sent personal message to user %s.", target_id)
    except Exception as exc:
        logger.error("msg command failed for user %s: %s", target_id, exc)
        bot.reply_to(message, "❌ Failed to send message. User may have blocked the bot.")


@bot.message_handler(commands=["block"])
def block_user(message):
    if int(message.from_user.id) != ADMIN_ID:
        return
    parts = message.text.split()
    if len(parts) < 2:
        return bot.reply_to(message, "Usage: /block <user_id>")
    try:
        target_id = int(parts[1])
    except ValueError:
        return bot.reply_to(message, "Invalid user ID.")
    try:
        users_col.update_one({"user_id": target_id}, {"$set": {"blocked": True}})
        _invalidate_user_cache(target_id)
    except Exception as exc:
        logger.error("block DB error for %s: %s", target_id, exc)
        return bot.reply_to(message, "❌ DB error. User not blocked. Check logs.")
    try:
        bot.send_message(target_id, "\u26d4 Your account has been blocked for violating our terms of service.")
    except Exception as notify_exc:
        logger.warning("Notify failed for block %s: %s", target_id, notify_exc)
    bot.reply_to(message, f"\U0001f6ab User {target_id} blocked!")


@bot.message_handler(commands=["unblock"])
def unblock_user(message):
    if int(message.from_user.id) != ADMIN_ID:
        return
    parts = message.text.split()
    if len(parts) < 2:
        return bot.reply_to(message, "Usage: /unblock <user_id>")
    try:
        target_id = int(parts[1])
    except ValueError:
        return bot.reply_to(message, "Invalid user ID.")
    try:
        users_col.update_one(
            {"user_id": target_id},
            {
                "$set":   {"blocked": False, "fp_flagged": False, "ip_flagged": False,
                           "block_reason": "", "device_exempt": True},
                "$unset": {"fingerprint": "", "ip": ""},
            },
        )
        _invalidate_user_cache(target_id)
    except Exception as exc:
        logger.error("unblock DB error for %s: %s", target_id, exc)
        return bot.reply_to(message, "❌ DB error. User not unblocked. Check logs.")
    try:
        bot.send_message(target_id, "\u2705 Your account has been unblocked!", parse_mode="Markdown")
    except Exception as notify_exc:
        logger.warning("Notify failed for unblock %s: %s", target_id, notify_exc)
    bot.reply_to(message, f"\u2705 User {target_id} unblocked!")


@bot.message_handler(commands=["listbanned"])
def cmd_list_banned(message):
    if int(message.from_user.id) != ADMIN_ID:
        return
    try:
        total  = users_col.count_documents({"blocked": True})
        banned = list(
            users_col.find(
                {"blocked": True},
                {"user_id": 1, "username": 1, "coins": 1, "block_reason": 1, "blocked_at": 1, "_id": 0},
            ).limit(20)
        )
        if not banned:
            return bot.reply_to(message, "\u2705 No banned users found.")

        def _safe_date(val):
            if val is None: return "Unknown"
            if hasattr(val, "strftime"): return val.strftime("%Y-%m-%d")
            return str(val)[:10]

        def _esc(text):
            return str(text).replace("_", "\\_").replace("*", "\\*").replace("`", "\\`")

        lines = [f"\U0001f6ab *Banned Users* (Total: {total}, showing up to 20)\n"]
        for u in banned:
            uid     = u.get("user_id", "?")
            uname   = f"@{_esc(u['username'])}" if u.get("username") else "\u2014"
            coins   = u.get("coins", 0)
            reason  = _esc(u.get("block_reason") or "No reason")
            blk_str = _safe_date(u.get("blocked_at"))
            lines.append(f"\u2022 `{uid}` {uname}\n  \U0001f4b0 {coins} coins | \U0001f4c5 {blk_str}\n  \u2757 {reason}")

        text = "\n".join(lines)
        if len(text) <= 4096:
            bot.reply_to(message, text, parse_mode="Markdown")
        else:
            for i in range(0, len(text), 4000):
                bot.send_message(message.chat.id, text[i:i+4000], parse_mode="Markdown")
    except Exception as exc:
        logger.error("listbanned error: %s", exc)
        bot.reply_to(message, f"\u274c Error: {exc}")


@bot.message_handler(commands=["searchuser"])
def cmd_search_user(message):
    if int(message.from_user.id) != ADMIN_ID:
        return
    parts = message.text.split(maxsplit=1)
    if len(parts) < 2:
        return bot.reply_to(
            message,
            "Usage:\n\u2022 `/searchuser 123456789` \u2014 search by Telegram ID\n"
            "\u2022 `/searchuser Daksh` \u2014 search by name",
            parse_mode="Markdown",
        )
    query_raw = parts[1].strip().lstrip("@")
    try:
        user = None
        if query_raw.lstrip("-").isdigit():
            user = users_col.find_one({"user_id": int(query_raw)})
        if not user:
            safe_q      = re.escape(query_raw)
            users_found = list(
                users_col.find(
                    {"username": {"$regex": safe_q, "$options": "i"}},
                    {"user_id": 1, "username": 1, "coins": 1, "blocked": 1,
                     "block_reason": 1, "joined": 1, "referral_count": 1, "_id": 0},
                ).limit(5)
            )
            if len(users_found) == 1:
                user = users_found[0]
            elif len(users_found) > 1:
                lines = [f"\U0001f50d *{len(users_found)} users found for* `{query_raw}`:\n"]
                for u in users_found:
                    status = "\U0001f6ab" if u.get("blocked") else "\u2705"
                    _uname = u.get('username') or '—'
                    lines.append(f"{status} `{u.get('user_id', '?')}` \u2014 {_uname} | \U0001f4b0{u.get('coins', 0)}")
                lines.append("\n_Use /searchuser <ID> to get full details._")
                return bot.reply_to(message, "\n".join(lines), parse_mode="Markdown")

        if not user:
            return bot.reply_to(message, f"\u274c No user found for `{query_raw}`", parse_mode="Markdown")

        def _safe_date(val):
            if val is None: return "Unknown"
            if hasattr(val, "strftime"): return val.strftime("%Y-%m-%d")
            return str(val)[:10]

        uid      = user.get("user_id", "?")
        uname    = user.get("username") or "\u2014"
        coins    = user.get("coins", 0)
        blocked  = "\U0001f6ab Banned" if user.get("blocked") else "\u2705 Active"
        reason   = user.get("block_reason") or "\u2014"
        joined_s = _safe_date(user.get("joined"))
        refs     = user.get("referral_count", 0)
        text     = (
            f"\U0001f464 *User Info*\n\u2501\u2501\u2501\u2501\u2501\u2501\u2501\u2501\u2501\u2501\u2501\u2501\u2501\u2501\n"
            f"\U0001f194 ID: `{uid}`\n"
            f"\U0001f4db Name: {uname}\n"
            f"\U0001f4c5 Joined: {joined_s}\n"
            f"\U0001f4b0 Coins: {coins}\n"
            f"\U0001f465 Referrals: {refs}\n"
            f"\U0001f512 Status: {blocked}\n"
            f"\u2757 Ban Reason: {reason}"
        )
        bot.reply_to(message, text, parse_mode="Markdown")
    except Exception as exc:
        logger.error("searchuser error: %s", exc)
        bot.reply_to(message, f"\u274c Error: {exc}")


# ============================================================
# TASK DISPLAY NAMES + BROADCAST HELPERS
# ============================================================

TASK_DISPLAY_NAMES = {
    "yt1":   "\U0001f4fa YouTube Task 1",
    "yt2":   "\U0001f4fa YouTube Task 2",
    "yt3":   "\U0001f4fa YouTube Task 3",
    "web1":  "\U0001f310 Website Task 1",
    "web2":  "\U0001f310 Website Task 2",
    "web3":  "\U0001f310 Website Task 3",
    "slot3": "\U0001f31f Sponsor Slot 3 (Code Verification)",
    "slot4": "\U0001f310 Sponsor Slot 4 (Website Verify)",
}


def _broadcast_to_all_users(notice: str, admin_chat_id: int, summary_label: str) -> None:
    sent = failed = 0
    try:
        cursor = users_col.find(
            {"$or": [{"blocked": {"$exists": False}}, {"blocked": False}]},
            {"user_id": 1, "_id": 0},
        )
        for u in cursor:
            uid = u.get("user_id")
            if not uid:
                continue
            try:
                bot.send_message(int(uid), notice, parse_mode="Markdown", disable_web_page_preview=True)
                sent += 1
                time.sleep(0.05)
            except Exception:
                failed += 1
    except Exception as exc:
        logger.error("Broadcast cursor error (%s): %s", summary_label, exc)
    logger.info("Broadcast '%s' done: sent=%d, failed=%d", summary_label, sent, failed)
    try:
        bot.send_message(
            admin_chat_id,
            f"\U0001f4e2 *Broadcast Complete*\n\n{summary_label}\n\u2705 Sent: *{sent}*\n\u274c Failed: *{failed}*",
            parse_mode="Markdown",
        )
    except Exception as exc:
        logger.warning("Admin broadcast summary failed: %s", exc)


def _spawn_broadcast(notice: str, admin_chat_id: int, summary_label: str) -> None:
    threading.Thread(
        target=_broadcast_to_all_users,
        args=(notice, admin_chat_id, summary_label),
        daemon=True,
        name=f"broadcast-{summary_label[:30]}",
    ).start()


def _broadcast_task_update(task_id: str, new_code: str, admin_chat_id: int) -> None:
    display     = TASK_DISPLAY_NAMES.get(task_id, task_id.upper())
    is_one_time = task_id in ONE_TIME_TASK_IDS
    if is_one_time:
        notice = (
            f"\U0001f389 *New Task Available!*\n\n"
            f"{display} has been refreshed with a new code.\n"
            f"Open the Mini App and complete it to earn coins! \U0001fa99"
        )
    else:
        notice = (
            f"\U0001f504 *Task Code Updated!*\n\n"
            f"{display} has a fresh code today.\n"
            f"Open the Mini App, watch/visit the link, and enter the new code to earn! \U0001fa99"
        )
    _broadcast_to_all_users(
        notice, admin_chat_id, summary_label=f"Task: `{task_id}` \u2192 `{new_code}`"
    )


@bot.message_handler(commands=["settask"])
def set_task_code(message):
    if int(message.from_user.id) != ADMIN_ID:
        return
    parts    = message.text.split()
    if len(parts) < 3:
        return bot.reply_to(message, "Usage: /settask <task_id> <new_code> [silent]")
    task_id  = parts[1].lower()
    new_code = parts[2].upper()
    silent   = len(parts) >= 4 and parts[3].lower() in {"silent", "quiet", "nobroadcast", "no"}

    if task_id not in TASK_CODES:
        return bot.reply_to(message, f"Invalid task ID. Valid: {', '.join(TASK_CODES.keys())}")

    TASK_CODES[task_id] = new_code
    global _task_codes_cache, _task_codes_cache_time
    _task_codes_cache      = None
    _task_codes_cache_time = 0.0

    if silent:
        bot.reply_to(
            message,
            f"\u2705 Task `{task_id}` code updated to `{new_code}`!\n\U0001f515 Silent mode \u2014 no user notification sent.",
            parse_mode="Markdown",
        )
        return

    bot.reply_to(
        message,
        f"\u2705 Task `{task_id}` code updated to `{new_code}`!\n\U0001f4e2 Broadcasting to all users in background...",
        parse_mode="Markdown",
    )
    threading.Thread(
        target=_broadcast_task_update,
        args=(task_id, new_code, int(message.chat.id)),
        daemon=True,
        name=f"task-broadcast-{task_id}",
    ).start()


@bot.message_handler(commands=["setlottery"])
def set_lottery_command(message):
    if int(message.from_user.id) != ADMIN_ID:
        return
    parts = message.text.split()
    if len(parts) < 3:
        cur = get_lottery_config()
        return bot.reply_to(
            message,
            "Usage: `/setlottery <ticket_price> <prize> [active|inactive]`\n\n"
            f"Current \u2192 ticket: `{cur['ticket_price']}` \U0001fa99, prize: `{cur['prize']}` \U0001fa99, "
            f"status: `{'ACTIVE' if cur['active'] else 'DISABLED'}`",
            parse_mode="Markdown",
        )
    try:
        new_price = int(parts[1])
        new_prize = int(parts[2])
        if new_price <= 0 or new_prize <= 0:
            return bot.reply_to(message, "Ticket price and prize must be positive.")
    except ValueError:
        return bot.reply_to(message, "Invalid numbers. Usage: /setlottery <ticket_price> <prize> [active|inactive]")
    active_flag = True
    if len(parts) >= 4 and parts[3].lower() in {"inactive", "off", "disable", "stop"}:
        active_flag = False
    config_col.update_one(
        {"_id": "lottery_config"},
        {"$set": {"ticket_price": new_price, "prize": new_prize, "active": active_flag}},
        upsert=True,
    )
    _bust_lottery_cache()
    bot.reply_to(
        message,
        f"\U0001f3b0 *Lottery Updated!*\n\n"
        f"\U0001f3ab Ticket Price: `{new_price}` \U0001fa99\n"
        f"\U0001f3c6 Prize: `{new_prize}` \U0001fa99\n"
        f"\U0001f4ca Status: `{'ACTIVE ✅' if active_flag else 'DISABLED ❌'}`\n\n"
        "_Note: Today's existing round keeps its locked-in values. New settings apply from next round (00:00 UTC)._",
        parse_mode="Markdown",
    )


@bot.message_handler(commands=["lotterystats"])
def lottery_stats_command(message):
    if int(message.from_user.id) != ADMIN_ID:
        return
    cfg          = get_lottery_config()
    rid          = _today_round_id()
    rdoc         = lottery_col.find_one({"_id": rid}) or {}
    participants = rdoc.get("participants", [])
    ticket_price = rdoc.get("ticket_price", cfg["ticket_price"])
    prize        = rdoc.get("prize", cfg["prize"])
    pool         = len(participants) * ticket_price
    profit       = pool - prize if participants else 0
    last         = lottery_col.find_one({"drawn": True, "winner": {"$ne": None}}, sort=[("drawn_at", -1)]) or {}
    last_line    = ""
    if last:
        last_line = (
            f"\n\n*Last Round:* `{last.get('_id', '?')}`\n"
            f"\U0001f3c6 Winner: `{last.get('winner', '?')}` won `{last.get('prize', 0)}` \U0001fa99"
        )
    bot.reply_to(
        message,
        f"\U0001f3b0 *Lottery \u2014 Today*\n\n"
        f"Round: `{rid}`\n"
        f"\U0001f4b0 Status: `{'ACTIVE' if cfg['active'] else 'DISABLED'}`\n"
        f"\U0001f3ab Ticket Price: `{ticket_price}` \U0001fa99\n"
        f"\U0001f3c6 Prize: `{prize}` \U0001fa99\n"
        f"\U0001f465 Tickets Sold: `{len(participants)}`\n"
        f"\U0001f4b5 Pool Collected: `{pool}` \U0001fa99\n"
        f"\U0001f4c8 Net Burn (pool - prize): `{profit}` \U0001fa99\n"
        f"\U0001f3b2 Drawn: `{'YES ✅' if rdoc.get('drawn') else 'NO ⏳'}`"
        f"{last_line}",
        parse_mode="Markdown",
    )


@bot.message_handler(commands=["drawlottery"])
def draw_lottery_command(message):
    """Admin: manually pick a winner. Uses shared _perform_auto_draw()."""
    if int(message.from_user.id) != ADMIN_ID:
        return
    rid    = _today_round_id()
    result = _perform_auto_draw(rid, notify_chat_id=int(message.chat.id))
    if not result["success"]:
        bot.reply_to(message, f"\u26a0\ufe0f {result['message']}")
        return
    bot.reply_to(
        message,
        f"\U0001f389 *Lottery Drawn!*\n\n"
        f"Round: `{rid}`\n"
        f"\U0001f3c6 Winner: `{result['winner_id']}`\n"
        f"\U0001f4b0 Prize: `{result['prize']}` \U0001fa99\n"
        f"\U0001f465 Total Tickets: `{result['participants']}`\n\n"
        f"_Notifying all participants in background..._",
        parse_mode="Markdown",
    )


@bot.message_handler(commands=["penalty"])
def penalize_user(message):
    if int(message.from_user.id) != ADMIN_ID:
        return
    parts = message.text.split()
    if len(parts) < 2:
        return bot.reply_to(message, "Usage: /penalty <user_id> [amount]\nDefault: 200 coins")
    try:
        target_id = int(parts[1])
        amount    = int(parts[2]) if len(parts) >= 3 else 200
        if amount <= 0:
            return bot.reply_to(message, "Amount must be greater than 0.")
    except ValueError:
        return bot.reply_to(message, "Invalid user ID or amount.")
    user = users_col.find_one({"user_id": target_id})
    if not user:
        return bot.reply_to(message, f"User {target_id} not found.")
    current  = user.get("coins", 0)
    new_bal  = max(0, current - amount)
    deducted = current - new_bal
    users_col.update_one({"user_id": target_id}, {"$set": {"coins": new_bal}})
    try:
        bot.send_message(
            target_id,
            f"\u26a0\ufe0f *Penalty Applied!*\n\n"
            f"`{deducted}` coins deducted.\n"
            f"New Balance: `{new_bal}` \U0001fa99\n\n"
            f"Reason: Rule violation.",
            parse_mode="Markdown",
        )
    except Exception as notify_exc:
        logger.warning("Notify failed for penalty %s: %s", target_id, notify_exc)
    bot.reply_to(
        message,
        f"\u26a0\ufe0f Penalty applied: {deducted} coins deducted from user {target_id}. New balance: {new_bal}.",
    )


@bot.message_handler(commands=["addcodefilter"])
def add_code_filter_command(message):
    if int(message.from_user.id) != ADMIN_ID:
        return
    parts = message.text.split(None, 1)
    if len(parts) < 2:
        return bot.reply_to(message, "Usage: /addcodefilter CODE\nExample: /addcodefilter ABC")
    code = parts[1].strip()
    if not code or len(code) > 80:
        return bot.reply_to(message, "Invalid code. Maximum length is 80 characters.")
    pattern = rf"\b{re.escape(code)}\b"
    try:
        code_filter_rules_col.update_one(
            {"pattern": pattern},
            {"$set": {
                "pattern":    pattern,
                "label":      code,
                "active":     True,
                "created_at": datetime.utcnow().isoformat(),
                "created_by": ADMIN_ID,
            }},
            upsert=True,
        )
        bot.reply_to(message, f"Code filter added: {code}")
    except Exception as exc:
        logger.error("add_code_filter_command error: %s", exc)
        bot.reply_to(message, "Server error while adding code filter.")


@bot.message_handler(commands=["addcodepattern"])
def add_code_pattern_command(message):
    if int(message.from_user.id) != ADMIN_ID:
        return
    parts = message.text.split(None, 1)
    if len(parts) < 2:
        return bot.reply_to(message, r"Usage: /addcodepattern REGEX")
    pattern = parts[1].strip()
    if not pattern or len(pattern) > 200:
        return bot.reply_to(message, "Invalid pattern. Maximum length is 200 characters.")
    try:
        re.compile(pattern)
        code_filter_rules_col.update_one(
            {"pattern": pattern},
            {"$set": {
                "pattern":    pattern,
                "label":      pattern,
                "active":     True,
                "created_at": datetime.utcnow().isoformat(),
                "created_by": ADMIN_ID,
            }},
            upsert=True,
        )
        bot.reply_to(message, f"Code pattern added: {pattern}")
    except re.error as exc:
        bot.reply_to(message, f"Invalid regex pattern: {exc}")
    except Exception as exc:
        logger.error("add_code_pattern_command error: %s", exc)
        bot.reply_to(message, "Server error while adding code pattern.")


@bot.message_handler(commands=["listcodefilters"])
def list_code_filters_command(message):
    if int(message.from_user.id) != ADMIN_ID:
        return
    try:
        rules = list(
            code_filter_rules_col.find({"active": True}, {"_id": 0, "label": 1, "pattern": 1}).limit(50)
        )
        lines = [
            "Active group code filters:",
            "Default: uppercase 3-letter codes",
            "Default: 3-number codes",
        ]
        for idx, rule in enumerate(rules, start=1):
            lines.append(f"{idx}. {rule.get('label') or rule.get('pattern')}")
        bot.reply_to(message, "\n".join(lines))
    except Exception as exc:
        logger.error("list_code_filters_command error: %s", exc)
        bot.reply_to(message, "Server error while listing code filters.")


@bot.message_handler(commands=["delcodefilter"])
def delete_code_filter_command(message):
    if int(message.from_user.id) != ADMIN_ID:
        return
    parts = message.text.split(None, 1)
    if len(parts) < 2:
        return bot.reply_to(message, "Usage: /delcodefilter CODE")
    code          = parts[1].strip()
    exact_pattern = rf"\b{re.escape(code)}\b"
    try:
        result = code_filter_rules_col.update_many(
            {"$or": [{"label": code}, {"pattern": code}, {"pattern": exact_pattern}]},
            {"$set": {"active": False, "deleted_at": datetime.utcnow().isoformat()}},
        )
        if result.modified_count:
            bot.reply_to(message, f"Code filter removed: {code}")
        else:
            bot.reply_to(message, "No matching custom code filter found.")
    except Exception as exc:
        logger.error("delete_code_filter_command error: %s", exc)
        bot.reply_to(message, "Server error while deleting code filter.")


@bot.message_handler(commands=["resetcodeviolations"])
def reset_code_violations_command(message):
    if int(message.from_user.id) != ADMIN_ID:
        return
    if not is_group_chat(message):
        return bot.reply_to(message, "Use this command inside the group where you want to reset violations.")
    group_code_violations_col.delete_many({"chat_id": message.chat.id})
    bot.reply_to(message, "Code violation counts reset for this group.")


@bot.message_handler(
    func=lambda message: (
        GROUP_CODE_FILTER_ENABLED
        and is_group_chat(message)
        and bool(getattr(message, "text", ""))
        and not message.text.strip().startswith("/")
    ),
    content_types=["text"],
)
def group_code_filter_handler(message):
    text            = message.text or ""
    matched_pattern = message_matches_group_code_filter(text)
    if not matched_pattern:
        return
    chat_id             = message.chat.id
    user_id             = message.from_user.id
    can_delete, can_ban = bot_has_group_moderation_rights(chat_id)
    if not can_delete:
        logger.warning("Group code filter matched in %s but bot cannot delete messages.", chat_id)
        return
    try:
        bot.delete_message(chat_id, message.message_id)
        logger.info(
            "Deleted group code message | chat_id: %s | user_id: %s | pattern: %s",
            chat_id, user_id, matched_pattern,
        )
    except Exception as exc:
        logger.warning("Failed to delete group code message in %s from %s: %s", chat_id, user_id, exc)
        return
    violations = record_group_code_violation(chat_id, user_id)
    if violations <= GROUP_CODE_MAX_VIOLATIONS:
        return
    try:
        member = bot.get_chat_member(chat_id, user_id)
        if member.status in ("administrator", "creator"):
            logger.warning(
                "User %s exceeded code violations in %s but is group admin/creator.", user_id, chat_id
            )
            return
    except Exception as exc:
        logger.warning(
            "Unable to verify user role before ban for %s in %s: %s", user_id, chat_id, exc
        )
    if not can_ban:
        logger.warning(
            "User %s exceeded code violations in %s but bot cannot ban users.", user_id, chat_id
        )
        return
    try:
        bot.ban_chat_member(chat_id, user_id)
        logger.info("Banned user %s from group %s after %s code violations.", user_id, chat_id, violations)
    except Exception as exc:
        logger.error("Failed to ban user %s from group %s: %s", user_id, chat_id, exc)


# ============================================================
# TOURNAMENT BOT COMMANDS
# ============================================================

@bot.message_handler(commands=["createtournament"])
def cmd_create_tournament(message):
    """Admin: /createtournament — Naya tournament create karo.
    Format:
      /createtournament Title | Mode | Map | Date | Time | EntryFee | MaxSlots | PrizePool
    Mode: Solo / Duo / Squad
    Example (Solo):
      /createtournament FF Solo Cup | Solo | Kalahari | 20 June 2026 | 7:00 PM | 0 | 100 | 5000 Coins
    Example (Duo):
      /createtournament FF Duo War | Duo | Bermuda | 21 June 2026 | 8:00 PM | 50 | 50 | 8000 Coins
    Example (Squad):
      /createtournament FF Grand Finals | Squad | Bermuda | 5 June 2026 | 8:00 PM | 0 | 50 | 5000 Coins
    """
    if int(message.from_user.id) != ADMIN_ID:
        return
    text  = message.text or ""
    parts = text.split(None, 1)
    if len(parts) < 2:
        return bot.reply_to(
            message,
            "📋 *Usage:*\n"
            "`/createtournament Title | Mode | Map | Date | Time | EntryFee | MaxSlots | PrizePool | Rounds | Description`\n\n"
            "*Mode options:* `Solo` / `Duo` / `Squad`\n"
            "*Rounds:* Number of rounds (1-10) — e.g. `3`\n"
            "*Description:* Max 100 words (optional)\n\n"
            "*Examples:*\n"
            "1-Round: `/createtournament FF Solo Cup | Solo | Kalahari | 20 Jun 2026 | 7:00 PM | 0 | 100 | 5000 Coins | 1 | Grand finale!`\n"
            "3-Round: `/createtournament FF Grand Finals | Squad | Bermuda | 5 Jun 2026 | 8:00 PM | 0 | 50 | 5000 Coins | 3 | 3 epic rounds!`\n\n"
            "⚠️ EntryFee, MaxSlots aur Rounds sirf number mein dena hai.\n"
            "👥 *MaxSlots = kitni TEAMS khelengi.* Players auto banenge: Solo x1, Duo x2, Squad x4 (12 slots Squad = 48 players).\n"
            "💡 Individual prizes: `/setprizes <tid> 1st:5000 Coins | 2nd:3000 Coins | 3rd:1000 Coins`",
            parse_mode="Markdown",
        )

    fields = [f.strip() for f in parts[1].split("|")]
    if len(fields) < 8:
        return bot.reply_to(
            message,
            "❌ *8 fields minimum chahiye, `|` se alag karo:*\n"
            "`Title | Mode | Map | Date | Time | EntryFee | MaxSlots | PrizePool | Rounds | Description`\n\n"
            "*Mode:* `Solo` / `Duo` / `Squad` | *Rounds:* 1-10",
            parse_mode="Markdown",
        )

    title, mode, map_, date, t_time, entry_fee_str, max_p_str, prize_pool = fields[:8]
    # Rounds is 9th field, description is 10th (both optional, backward-compat)
    if len(fields) >= 9:
        rounds_str = fields[8].strip()
        if rounds_str.isdigit():
            total_rounds = max(1, min(10, int(rounds_str)))
            description  = fields[9] if len(fields) >= 10 else ""
        else:
            # User ne rounds skip kiya, treat as description (backward compat)
            total_rounds = 1
            description  = rounds_str
    else:
        total_rounds = 1
        description  = ""
    # Limit description to 100 words
    if description:
        words = description.split()
        if len(words) > 100:
            description = " ".join(words[:100]) + "..."
        description = sanitize_text(description, max_length=600)

    # Validate mode
    mode_clean = mode.strip().capitalize()
    if mode_clean not in ("Solo", "Duo", "Squad"):
        return bot.reply_to(
            message,
            f"❌ Mode `{mode}` invalid hai. Sirf `Solo`, `Duo`, ya `Squad` allowed hai.",
            parse_mode="Markdown",
        )
    mode = mode_clean

    try:
        entry_fee  = int(entry_fee_str)
        max_slots = int(max_p_str)
    except ValueError:
        return bot.reply_to(message, "❌ EntryFee aur MaxSlots sirf number mein dena hai. Example: `0` ya `12`.", parse_mode="Markdown")
    if entry_fee < 0:
        return bot.reply_to(message, "❌ EntryFee negative nahi ho sakta.")
    if max_slots < 1:
        return bot.reply_to(message, "❌ MaxSlots kam se kam 1 hona chahiye.")
    team_size   = _team_size_for_mode(mode)
    max_players = max_slots * team_size

    try:
        # Check MAX_TOURNAMENTS limit
        active_count = tournaments_col.count_documents({"active": True, "status": {"$ne": "completed"}})
        if active_count >= MAX_TOURNAMENTS:
            return bot.reply_to(
                message,
                f"❌ Maximum *{MAX_TOURNAMENTS}* active tournaments allowed!\n"
                f"Pehle kisi finished tournament ko `/deletetournament <tournament_id> yes` se hata do.",
                parse_mode="Markdown",
            )

        tid = f"t_{int(time.time())}"
        _n = 1
        while tournaments_col.find_one({"tournament_id": tid}, {"_id": 1}):
            _n += 1
            tid = f"t_{int(time.time())}_{_n}"
        match_dt = _parse_tournament_datetime(date, t_time)
        tournaments_col.update_one(
            {"tournament_id": tid},
            {"$setOnInsert": {"team_id_counter": 0},
             "$set": {
                "tournament_id": tid,
                "title":         sanitize_text(title, max_length=100),
                "mode":          sanitize_text(mode, max_length=30),
                "map":           sanitize_text(map_, max_length=30),
                "date":          sanitize_text(date, max_length=30),
                "time":          sanitize_text(t_time, max_length=30),
                "match_time":    match_dt,   # used for the countdown timer; None if unparseable
                "entry_fee":     entry_fee,
                "max_slots":     max_slots,     # kitni teams
                "max_players":   max_players,   # total players = slots x team size
                "prize_pool":    sanitize_text(prize_pool, max_length=200),
                "description":   description,
                "prizes":        [],
                "total_rounds":  total_rounds,
                "current_round": 0,
                "status":        "coming_soon",
                "active":        True,
                "created_at":    datetime.utcnow(),
                "created_by":    ADMIN_ID,
            }},
            upsert=True,
        )
        mode_emoji = {"Solo": "🎯", "Duo": "🤝", "Squad": "🛡️"}.get(mode, "🎮")
        timer_note = "" if match_dt else "\n⚠️ *Date/Time format samajh nahi aaya — countdown timer nahi dikhega.* `/setmatchtime` se fix kar sakte ho."
        bot.reply_to(
            message,
            f"✅ *Tournament Created!*\n\n"
            f"🏆 *Title:* {title}\n"
            f"{mode_emoji} *Mode:* {mode}  |  🗺 *Map:* {map_}\n"
            f"📅 *Date:* {date}  |  ⏰ *Time:* {t_time}\n"
            f"💰 *Entry Fee:* {entry_fee} 🪙 (₹ fee ke liye /setentryfee)\n"
            f"🎯 *Slots (Teams):* {max_slots}\n"
            f"👥 *Max Players:* {max_players} ({team_size} per team)\n"
            f"🏅 *Prize Pool:* {prize_pool}\n"
            f"🔄 *Rounds:* {total_rounds}\n\n"
            f"📌 *Status:* Coming Soon\n"
            f"📝 *Description:* {description[:80] + '...' if description and len(description) > 80 else description or '—'}\n"
            f"🆔 *Tournament ID:* `{tid}`\n"
            f"{timer_note}\n\n"
            f"*Next steps:*\n"
            f"• Prizes: `/setprizes {tid} 1st:5000 Coins | 2nd:3000 Coins | 3rd:1000 Coins`\n"
            f"• Registration open: `/tournamentstatus {tid} registration_open`\n"
            f"• Start Round 1: `/startround {tid}`\n"
            f"• Add result: `/addresult {tid} 1 T001 1 8`",
            parse_mode="Markdown",
        )
        logger.info("Admin created tournament: %s", tid)
    except Exception as exc:
        logger.error("cmd_create_tournament error: %s", exc)
        bot.reply_to(message, "❌ Server error. Please try again.")


@bot.message_handler(commands=["setmatchtime"])
def cmd_set_match_time(message):
    """Admin: /setmatchtime <tournament_id> <Date> <Time>
    Sets/fixes the exact match datetime that drives the registration-open
    countdown timer, without needing to recreate the tournament.
    Example: /setmatchtime t_123456 20 June 2026 7:00 PM
    """
    if int(message.from_user.id) != ADMIN_ID:
        return
    parts = message.text.split(None, 2)
    if len(parts) < 3:
        return bot.reply_to(
            message,
            "📋 *Usage:*\n"
            "`/setmatchtime <tournament_id> <Date> <Time>`\n\n"
            "*Example:* `/setmatchtime t_123456 20 June 2026 7:00 PM`\n\n"
            "Tournament IDs dekhne ke liye: `/listtournaments`",
            parse_mode="Markdown",
        )
    tid = parts[1].strip()
    rest = parts[2].strip()
    # Time is always the trailing "H:MM AM/PM" (or "HH:MM") token(s); date is everything before it.
    m = re.search(r"(\d{1,2}(:\d{2})?\s*(AM|PM|am|pm)?)\s*$", rest)
    if not m:
        return bot.reply_to(message, "❌ Time samajh nahi aaya. Example: `20 June 2026 7:00 PM`", parse_mode="Markdown")
    time_str = m.group(1).strip()
    date_str = rest[:m.start()].strip()

    try:
        t = tournaments_col.find_one({"tournament_id": tid}, {"tournament_id": 1})
        if not t:
            return bot.reply_to(message, "❌ Tournament nahi mila. `/listtournaments` check karo.")

        match_dt = _parse_tournament_datetime(date_str, time_str)
        if not match_dt:
            return bot.reply_to(
                message,
                "❌ Date/Time format samajh nahi aaya.\n"
                "Supported: `20 June 2026 7:00 PM`, `20/06/2026 19:00`, `2026-06-20 7:00 PM`",
                parse_mode="Markdown",
            )

        tournaments_col.update_one(
            {"tournament_id": tid},
            {"$set": {"date": date_str, "time": time_str, "match_time": match_dt}},
        )
        bot.reply_to(
            message,
            f"✅ Match time set for `{tid}`:\n"
            f"📅 {date_str} ⏰ {time_str} (IST)\n\n"
            f"Countdown timer ab registration-open card pe dikhega.",
            parse_mode="Markdown",
        )
        logger.info("Admin set match_time for %s: %s %s", tid, date_str, time_str)
    except Exception as exc:
        logger.error("setmatchtime error: %s", exc)
        bot.reply_to(message, "❌ Server error. Please try again.")


@bot.message_handler(commands=["tournamentstatus"])
def cmd_tournament_status(message):
    """Admin: /tournamentstatus <tournament_id> <status>
    Example: /tournamentstatus t_123456 registration_open
    """
    if int(message.from_user.id) != ADMIN_ID:
        return

    valid = {
        "coming_soon":         "📣 Coming Soon",
        "registration_open":   "✅ Registration Open",
        "registration_closed": "🔒 Registration Closed",
        "match_live":          "🔴 Match Live",
        "completed":           "🏁 Completed",
    }
    parts = message.text.split()
    if len(parts) < 3 or parts[2] not in valid:
        opts = "\n".join([f"  `{k}`" for k in valid])
        return bot.reply_to(
            message,
            "📋 *Usage:*\n"
            "`/tournamentstatus <tournament_id> <status>`\n\n"
            f"*Valid statuses:*\n{opts}\n\n"
            "Tournament IDs dekhne ke liye: `/listtournaments`",
            parse_mode="Markdown",
        )

    tid    = parts[1].strip()
    status = parts[2].strip()
    try:
        _cur = tournaments_col.find_one({"tournament_id": tid, "active": True}, {"status": 1})
        if not _cur:
            return bot.reply_to(
                message,
                f"❌ Tournament `{tid}` nahi mila.\nIDs dekhne ke liye: `/listtournaments`",
                parse_mode="Markdown",
            )
        _cur_status = _cur.get("status", "coming_soon")
        _order = {k: i for i, k in enumerate(TOURNAMENT_STATES)}
        if _cur_status == "completed" and status != "completed":
            return bot.reply_to(message, "❌ Completed tournament dobara open nahi ho sakta. Naya tournament banao.")
        if _order.get(status, 0) < _order.get(_cur_status, 0) and _cur_status == "match_live":
            return bot.reply_to(message, "❌ Match live hone ke baad status peeche nahi ja sakta (registration ya coming_soon par).")
        res = tournaments_col.update_one(
            {"tournament_id": tid, "active": True, "status": _cur_status},
            {"$set": {"status": status, **({"completed_at": datetime.utcnow()} if status == "completed" else {})}},
        )
        if res.matched_count == 0:
            return bot.reply_to(message, "⚠️ Status isi waqt kisi aur ne badal diya, dobara try karo.")
        bot.reply_to(
            message,
            f"✅ *Status Updated!*\n\n"
            f"🆔 Tournament: `{tid}`\n"
            f"New Status: *{valid[status]}*\n\n"
            f"{'🎉 Users ab register kar sakte hain!' if status == 'registration_open' else ''}"
            f"{'🔴 Match live ho gaya! All the best to players!' if status == 'match_live' else ''}"
            f"{'🏁 Complete. `/setwinners {tid}` se winners announce karo!' if status == 'completed' else ''}",
            parse_mode="Markdown",
        )
        logger.info("Admin set tournament %s status → %s", tid, status)
    except Exception as exc:
        logger.error("cmd_tournament_status error: %s", exc)
        bot.reply_to(message, "❌ Server error. Please try again.")


@bot.message_handler(commands=["tournamentinfo"])
def cmd_tournament_info(message):
    """Admin: /tournamentinfo <tournament_id> — Tournament ki full details dekho.
    IDs dekhne ke liye: /listtournaments
    """
    if int(message.from_user.id) != ADMIN_ID:
        return
    parts = message.text.split()
    if len(parts) < 2:
        return bot.reply_to(
            message,
            "📋 *Usage:* `/tournamentinfo <tournament_id>`\n\n"
            "Tournament IDs dekhne ke liye: `/listtournaments`",
            parse_mode="Markdown",
        )
    tid = parts[1].strip()
    try:
        t = tournaments_col.find_one({"tournament_id": tid, "active": True})
        if not t:
            return bot.reply_to(
                message,
                f"❌ Tournament `{tid}` nahi mila.\n`/listtournaments` se IDs dekho.",
                parse_mode="Markdown",
            )

        status_labels = {
            "coming_soon":         "📣 Coming Soon",
            "registration_open":   "✅ Registration Open",
            "registration_closed": "🔒 Registration Closed",
            "match_live":          "🔴 Match Live",
            "completed":           "🏁 Completed",
        }
        try:
            reg_count = tournament_registrations_col.count_documents({"tournament_id": tid})
        except Exception:
            reg_count = 0

        status_str    = status_labels.get(t.get("status", ""), t.get("status", "Unknown"))
        total_rounds  = int(t.get("total_rounds", 1))
        current_round = int(t.get("current_round", 0))
        rounds_str    = f"{current_round}/{total_rounds}"

        # Per-round room credentials breakdown
        rounds_info = ""
        try:
            rounds_docs = list(
                tournament_rounds_col.find(
                    {"tournament_id": tid}, {"_id": 0}
                ).sort("round_no", 1)
            )
            if rounds_docs:
                # BUG FIX T2: Backend "completed" save karta hai, "ended" nahi.
                # Isliye "completed" bhi map mein add kiya.
                round_status_labels = {
                    "pending":   "⏳ Pending",
                    "live":      "🔴 Live",
                    "completed": "✅ Completed",
                    "ended":     "✅ Ended",     # legacy support
                }
                rounds_info = "\n\n📋 *Rounds Breakdown:*\n"
                for r in rounds_docs:
                    rn  = r.get("round_no", "?")
                    rs  = round_status_labels.get(r.get("status", "pending"), r.get("status", ""))
                    rid = r.get("room_id") or "—"
                    rps = r.get("room_password") or "—"
                    rounds_info += (
                        f"  🔸 *Round {rn}:* {rs}\n"
                        f"     Room ID: `{rid}`  |  Pass: `{rps}`\n"
                    )
        except Exception:
            pass

        # BUG FIX T1: team_id_counter config_col mein nahi, tournaments_col ke
        # tournament document mein hota hai. Wahan se padhna chahiye.
        try:
            last_ctr = int(t.get("team_id_counter", 0))
            team_id_info = f"\n🎯 *Last Team ID:* `T{last_ctr:03d}` ({last_ctr} teams registered)" if last_ctr > 0 else ""
        except Exception:
            team_id_info = ""

        bot.reply_to(
            message,
            f"🏆 *Tournament Info*\n\n"
            f"📌 *Status:* {status_str}\n"
            f"🆔 *ID:* `{tid}`\n"
            f"🎮 *Title:* {t.get('title', 'N/A')}\n"
            f"⚔️ *Mode:* {t.get('mode', 'N/A')}  |  🗺 *Map:* {t.get('map', 'N/A')}\n"
            f"📅 *Date:* {t.get('date', 'N/A')}  |  ⏰ *Time:* {t.get('time', 'N/A')}\n"
            f"💰 *Entry Fee:* {_fee_label(t)}\n"
            f"🎯 *Slots (Teams):* {_tournament_slots(t)}\n"
            f"👥 *Max Players:* {_tournament_slots(t) * _team_size_for_mode(t.get('mode', 'Solo'))}\n"
            f"🏅 *Prize Pool:* {t.get('prize_pool', 'N/A')}\n"
            f"📝 *Registered:* {reg_count} / {_tournament_slots(t)} teams\n"
            f"🔁 *Rounds Progress:* {rounds_str} completed"
            f"{team_id_info}"
            f"{rounds_info}\n\n"
            f"*Commands for this tournament:*\n"
            f"• `/tournamentstatus {tid} <status>`\n"
            f"• `/tournamentregs {tid}`\n"
            f"• `/setwinners {tid} Nick:Reward | ...`\n"
            f"• `/setroomid {tid} RoomID | Password` — global room (sab rounds ke liye fallback)\n"
            f"• `/setroundroom {tid} <round_no> RoomID | Password` — specific round ka room 🔑\n"
            f"• `/roundinfo {tid} <round_no>` — round ki details\n"
            f"• `/canceltournament {tid}`",
            parse_mode="Markdown",
        )
    except Exception as exc:
        logger.error("cmd_tournament_info error: %s", exc)
        bot.reply_to(message, "❌ Server error. Please try again.")


@bot.message_handler(commands=["tournamentregs"])
def cmd_tournament_regs(message):
    """Admin: /tournamentregs — Active tournament ke registered players dekho."""
    if int(message.from_user.id) != ADMIN_ID:
        return
    parts = message.text.split()
    if len(parts) < 2:
        return bot.reply_to(
            message,
            "📋 *Usage:* `/tournamentregs <tournament_id>`\n\nIDs dekhne ke liye: `/listtournaments`",
            parse_mode="Markdown",
        )
    tid = parts[1].strip()
    try:
        t = tournaments_col.find_one({"tournament_id": tid, "active": True})
        if not t:
            return bot.reply_to(message, f"❌ Tournament `{tid}` nahi mila.\n`/listtournaments` se IDs dekho.", parse_mode="Markdown")

        regs = list(tournament_registrations_col.find(
            {"tournament_id": tid},
            {"_id": 0, "user_id": 1, "registration_type": 1,
             "ff_uid": 1, "ff_nickname": 1,
             "team_name": 1, "members": 1,
             "team_id": 1,
             "registered_at": 1}
        ).sort("registered_at", 1).limit(50))

        if not regs:
            return bot.reply_to(message, f"📋 *{t.get('title', 'Tournament')}* `[{tid}]`\n\nAbhi tak koi registration nahi aaya.", parse_mode="Markdown")

        mode     = (t.get("mode", "Solo") or "Solo").strip().lower()
        is_team  = mode in ("squad", "duo")
        lines    = [f"📋 *{t.get('title', 'Tournament')} — Registrations ({len(regs)})*\n🆔 `{tid}`\n"]

        for i, r in enumerate(regs, 1):
            reg_time = ""
            if r.get("registered_at"):
                try:
                    reg_time = _fmt_ist(r["registered_at"], "%d %b %I:%M %p")
                except Exception:
                    reg_time = ""

            rtype = r.get("registration_type", "solo")
            if rtype in ("squad", "duo") or is_team:
                # Team entry — show team name + all members
                t_emoji   = "🤝" if rtype == "duo" else "🛡️"
                team_name = r.get("team_name", "Unknown Team")
                members   = r.get("members") or []
                m_lines   = "  ".join(
                    [f"`{m.get('ff_uid','?')}` {m.get('ff_nickname','?')}" for m in members]
                ) if members else f"`{r.get('ff_uid','?')}` {r.get('ff_nickname','?')}"
                lines.append(
                    f"{i}. {t_emoji} `{r.get('team_id', '—')}` *{team_name}*\n"
                    f"   👑 TG: `{r.get('user_id', 'N/A')}`"
                    + (f"  |  {reg_time}" if reg_time else "") + "\n"
                    f"   {m_lines}"
                )
            else:
                # Solo entry
                lines.append(
                    f"{i}. `{r.get('team_id', '—')}` *{r.get('ff_nickname', 'N/A')}*\n"
                    f"   FF UID: `{r.get('ff_uid', 'N/A')}`  |  TG: `{r.get('user_id', 'N/A')}`"
                    + (f"  |  {reg_time}" if reg_time else "")
                )

        msg = "\n".join(lines)
        if len(msg) > 4000:
            msg = msg[:3980] + "\n\n_...aur bhi hain — pehle 50 dikha rahe hain._"

        bot.reply_to(message, msg, parse_mode="Markdown")
    except Exception as exc:
        logger.error("cmd_tournament_regs error: %s", exc)
        bot.reply_to(message, "❌ Server error. Please try again.")



# ============================================================
# 🔄 ROUND MANAGEMENT — Admin Bot Commands
# ============================================================

@bot.message_handler(commands=["startround"])
def cmd_start_round(message):
    """/startround <tournament_id> — Current tournament ka next round start karo."""
    if int(message.from_user.id) != ADMIN_ID:
        return
    parts = message.text.strip().split()
    if len(parts) < 2:
        return bot.reply_to(
            message,
            "📋 *Usage:* `/startround <tournament_id>`\n\n"
            "IDs dekhne ke liye: `/listtournaments`",
            parse_mode="Markdown",
        )
    tid = parts[1].strip()
    try:
        t = tournaments_col.find_one({"tournament_id": tid, "active": True})
        if not t:
            return bot.reply_to(message, f"❌ Tournament `{tid}` nahi mila.", parse_mode="Markdown")

        total_rounds   = int(t.get("total_rounds",  1))
        current_round  = int(t.get("current_round", 0))
        next_round     = current_round + 1

        if next_round > total_rounds:
            return bot.reply_to(
                message,
                f"❌ Sab rounds complete ho chuke hain! `{total_rounds}` rounds mein se `{total_rounds}` done.\n"
                f"Tournament finish karo: `/finishtournament {tid}`",
                parse_mode="Markdown",
            )

        # Check no round is already live
        live_round = tournament_rounds_col.find_one({"tournament_id": tid, "status": "live"})
        if live_round:
            return bot.reply_to(
                message,
                f"❌ Round *{live_round['round_no']}* already live hai! Pehle `/endround {tid}` karo.",
                parse_mode="Markdown",
            )

        now = datetime.utcnow()
        round_doc = {
            "tournament_id": tid,
            "round_no":      next_round,
            "room_id":       "",
            "room_password": "",
            "status":        "live",
            "started_at":    now,
            "ended_at":      None,
        }
        tournament_rounds_col.update_one(
            {"tournament_id": tid, "round_no": next_round},
            {"$set": round_doc},
            upsert=True,
        )
        tournaments_col.update_one(
            {"tournament_id": tid},
            {"$set": {"current_round": next_round, "status": "match_live"}},
        )

        bot.reply_to(
            message,
            f"✅ *Round {next_round} Started!*\n\n"
            f"🏆 *{t.get('title', 'Tournament')}* `[{tid}]`\n"
            f"🔄 Round: *{next_round} / {total_rounds}*\n"
            f"📌 Status: *Match Live*\n\n"
            f"*Next steps:*\n"
            # BUG FIX T3: Typo fix — `/setroomid` exist nahi karta, sahi command `/setroundroom` hai.
            f"• Set round room: `/setroundroom {tid} {next_round} RoomID | Password`\n"
            f"• Enter results: `/addresult {tid} {next_round} T001 1 8`\n"
            f"• End round: `/endround {tid}`",
            parse_mode="Markdown",
        )
        logger.info("Admin started round %s for tournament %s", next_round, tid)
    except Exception as exc:
        logger.error("cmd_start_round error: %s", exc)
        bot.reply_to(message, "❌ Server error. Please try again.")


@bot.message_handler(commands=["endround"])
def cmd_end_round(message):
    """/endround <tournament_id> — Current live round close karo."""
    if int(message.from_user.id) != ADMIN_ID:
        return
    parts = message.text.strip().split()
    if len(parts) < 2:
        return bot.reply_to(
            message,
            "📋 *Usage:* `/endround <tournament_id>`\n\nIDs: `/listtournaments`",
            parse_mode="Markdown",
        )
    tid = parts[1].strip()
    try:
        t = tournaments_col.find_one({"tournament_id": tid, "active": True})
        if not t:
            return bot.reply_to(message, f"❌ Tournament `{tid}` nahi mila.", parse_mode="Markdown")

        live_round = tournament_rounds_col.find_one({"tournament_id": tid, "status": "live"})
        if not live_round:
            return bot.reply_to(message, "❌ Koi round abhi live nahi hai.", parse_mode="Markdown")

        rnd_no = int(live_round["round_no"])
        tournament_rounds_col.update_one(
            {"tournament_id": tid, "round_no": rnd_no},
            {"$set": {"status": "completed", "ended_at": datetime.utcnow()}},
        )

        total_rounds  = int(t.get("total_rounds", 1))
        cur_round     = int(t.get("current_round", 0))
        remaining     = total_rounds - cur_round

        bot.reply_to(
            message,
            f"✅ *Round {rnd_no} Ended!*\n\n"
            f"🏆 *{t.get('title', 'Tournament')}* `[{tid}]`\n"
            f"✔️ Completed: *{cur_round} / {total_rounds}* rounds\n"
            f"⏳ Remaining: *{remaining}* round(s)\n\n"
            # BUG FIX (endround): Ternary inverted thi — remaining==0 matlab sab done,
            # toh sirf finishtournament dikhana chahiye. Pehle galti se "start next round"
            # suggest kar raha tha jab koi round bacha hi nahi tha.
            + (f"🏁 *All {total_rounds} rounds complete!*\n"
               f"Ab tournament finish karo: `/finishtournament {tid}`" if remaining == 0 else
               f"*Start next:* `/startround {tid}` — Round {cur_round + 1}\n"
               f"or `/nextround {tid}` — End + Start next automatically"),
            parse_mode="Markdown",
        )
        logger.info("Admin ended round %s for tournament %s", rnd_no, tid)
    except Exception as exc:
        logger.error("cmd_end_round error: %s", exc)
        bot.reply_to(message, "❌ Server error. Please try again.")


@bot.message_handler(commands=["nextround"])
def cmd_next_round(message):
    """/nextround <tournament_id> — End current round + start next round automatically."""
    if int(message.from_user.id) != ADMIN_ID:
        return
    parts = message.text.strip().split()
    if len(parts) < 2:
        return bot.reply_to(
            message,
            "📋 *Usage:* `/nextround <tournament_id>`\n\n"
            "Current round end hoga aur next round automatically start hoga.\n"
            "IDs: `/listtournaments`",
            parse_mode="Markdown",
        )
    tid = parts[1].strip()
    try:
        t = tournaments_col.find_one({"tournament_id": tid, "active": True})
        if not t:
            return bot.reply_to(message, f"❌ Tournament `{tid}` nahi mila.", parse_mode="Markdown")

        total_rounds  = int(t.get("total_rounds",  1))
        current_round = int(t.get("current_round", 0))
        next_round    = current_round + 1

        if next_round > total_rounds:
            return bot.reply_to(
                message,
                f"❌ Sab `{total_rounds}` rounds complete! Tournament finish karo:\n"
                f"`/finishtournament {tid}`",
                parse_mode="Markdown",
            )

        # End current live round (if any)
        live_round = tournament_rounds_col.find_one({"tournament_id": tid, "status": "live"})
        if live_round:
            tournament_rounds_col.update_one(
                {"tournament_id": tid, "round_no": int(live_round["round_no"])},
                {"$set": {"status": "completed", "ended_at": datetime.utcnow()}},
            )

        # Start next round
        now = datetime.utcnow()
        tournament_rounds_col.update_one(
            {"tournament_id": tid, "round_no": next_round},
            {"$set": {
                "tournament_id": tid,
                "round_no":      next_round,
                "room_id":       "",
                "room_password": "",
                "status":        "live",
                "started_at":    now,
                "ended_at":      None,
            }},
            upsert=True,
        )
        tournaments_col.update_one(
            {"tournament_id": tid},
            {"$set": {"current_round": next_round, "status": "match_live"}},
        )

        bot.reply_to(
            message,
            f"⏩ *Round {current_round} Ended → Round {next_round} Started!*\n\n"
            f"🏆 *{t.get('title', 'Tournament')}* `[{tid}]`\n"
            f"🔄 Current: *Round {next_round} / {total_rounds}*\n\n"
            f"• Set round room: `/setroundroom {tid} {next_round} RoomID | Password`\n"
            f"• Add results: `/addresult {tid} {next_round} T001 1 8`",
            parse_mode="Markdown",
        )
        logger.info("Admin moved to round %s for tournament %s", next_round, tid)
    except Exception as exc:
        logger.error("cmd_next_round error: %s", exc)
        bot.reply_to(message, "❌ Server error. Please try again.")


@bot.message_handler(commands=["addresult"])
def cmd_add_result(message):
    """Admin: /addresult <tournament_id> <round_no> <team_id> <rank> <kills> [booyah]"""
    if int(message.from_user.id) != ADMIN_ID:
        return
    parts = message.text.strip().split()
    if len(parts) < 6:
        return bot.reply_to(
            message,
            "📋 *Usage:* `/addresult <tournament_id> <round_no> <team_id> <rank> <kills> [booyah]`\n\n"
            "*Example:* `/addresult t_123456 1 T001 3 7 1`\n"
            "_T001 ne Round 1 mein 3rd place liya, 7 kills aur 1 Booyah_\n\n"
            "• booyah optional hai (default: 0)\n"
            "• Har Booyah = +5 Bonus Points\n"
            "Team IDs dekhne ke liye: `/tournamentregs <tid>`",
            parse_mode="Markdown",
        )
    tid, round_str, team_id_raw, rank_str, kills_str = parts[1], parts[2], parts[3], parts[4], parts[5]
    booyah_str = parts[6] if len(parts) >= 7 else "0"
    try:
        round_no = int(round_str)
        rank     = int(rank_str)
        kills    = max(0, int(kills_str))
        booyah   = max(0, int(booyah_str))
        team_id  = team_id_raw.upper().strip()
    except ValueError:
        return bot.reply_to(message, "❌ round_no, rank, kills aur booyah sirf number mein dena hai.", parse_mode="Markdown")

    if rank < 1:
        return bot.reply_to(message, "❌ Rank 1 ya usse zyada hona chahiye.", parse_mode="Markdown")

    try:
        t = tournaments_col.find_one({"tournament_id": tid, "active": True})
        if not t:
            return bot.reply_to(message, f"❌ Tournament `{tid}` nahi mila.", parse_mode="Markdown")

        # Get team info from registration
        reg = tournament_registrations_col.find_one(
            {"tournament_id": tid, "team_id": team_id},
            {"team_name": 1, "ff_nickname": 1, "_id": 0},
        )
        if not reg:
            return bot.reply_to(
                message,
                f"❌ Team `{team_id}` is tournament mein registered nahi hai.\n"
                f"Team IDs dekhne ke liye: `/tournamentregs {tid}`",
                parse_mode="Markdown",
            )

        team_name         = reg.get("team_name") or reg.get("ff_nickname") or team_id
        placement_points  = get_placement_points(rank)
        kill_points       = kills
        booyah_bonus      = booyah * 5
        total_points      = placement_points + kill_points + booyah_bonus

        tournament_results_col.update_one(
            {"tournament_id": tid, "round_no": round_no, "team_id": team_id},
            {"$set": {
                "tournament_id":    tid,
                "round_no":         round_no,
                "team_id":          team_id,
                "team_name":        team_name,
                "rank":             rank,
                "kills":            kills,
                "booyah":           booyah,
                "placement_points": placement_points,
                "kill_points":      kill_points,
                "booyah_bonus":     booyah_bonus,
                "total_points":     total_points,
                "recorded_at":      datetime.utcnow(),
            }},
            upsert=True,
        )

        rank_emojis = {1: "🥇", 2: "🥈", 3: "🥉"}
        rank_emoji  = rank_emojis.get(rank, "🏅")
        booyah_line = f"🟡 *Booyah:* {booyah} × 5 → {booyah_bonus} pts\n" if booyah > 0 else ""
        bot.reply_to(
            message,
            f"✅ *Result Saved!*\n\n"
            f"🆔 *Team:* `{team_id}` — {team_name}\n"
            f"{rank_emoji} *Placement:* #{rank} → {placement_points} pts\n"
            f"🔫 *Kills:* {kills} → {kill_points} pts\n"
            f"{booyah_line}"
            f"📊 *Total Round {round_no} Points:* *{total_points}*\n\n"
            f"Next team: `/addresult {tid} {round_no} T00X <rank> <kills> [booyah]`\n"
            f"Leaderboard: `/tournamentinfo {tid}`",
            parse_mode="Markdown",
        )
        logger.info("Result added: tournament=%s round=%s team=%s rank=%s kills=%s booyah=%s pts=%s", tid, round_no, team_id, rank, kills, booyah, total_points)
    except Exception as exc:
        logger.error("cmd_add_result error: %s", exc)
        bot.reply_to(message, "❌ Server error. Please try again.")




@bot.message_handler(commands=["bulkresult"])
def cmd_bulk_result(message):
    """Admin: /bulkresult <tournament_id> <round_no>  + next lines: <team_id> <rank> <kills> [booyah]"""
    if int(message.from_user.id) != ADMIN_ID:
        return
    lines = [l.strip() for l in (message.text or "").strip().split("\n") if l.strip()]
    head = lines[0].split() if lines else []
    if len(head) < 3 or len(lines) < 2:
        return bot.reply_to(
            message,
            "📋 *Usage:* ek message mein poora round ka result:\n\n"
            "`/bulkresult <tournament_id> <round_no>`\n"
            "`<team_id> <rank> <kills> [booyah]`\n"
            "`<team_id> <rank> <kills> [booyah]`\n\n"
            "*Example:*\n"
            "`/bulkresult t_123456 1`\n"
            "`T001 1 8 1`\n"
            "`T002 2 5`\n"
            "`T003 3 4`\n\n"
            "• Har team nayi line mein\n• booyah optional (default 0), har Booyah = +5 pts\n"
            "• Same team dobara dene par result update ho jata hai\n"
            "Team IDs: `/tournamentregs <tid>`",
            parse_mode="Markdown",
        )
    tid = head[1]
    try:
        round_no = int(head[2])
    except ValueError:
        return bot.reply_to(message, "❌ round_no number hona chahiye.")
    try:
        t = tournaments_col.find_one({"tournament_id": tid, "active": True})
        if not t:
            return bot.reply_to(message, f"❌ Tournament `{tid}` nahi mila.", parse_mode="Markdown")
        regs = {}
        for r in tournament_registrations_col.find(
            {"tournament_id": tid}, {"team_id": 1, "team_name": 1, "ff_nickname": 1, "_id": 0}
        ):
            if r.get("team_id"):
                regs[str(r["team_id"]).upper()] = r.get("team_name") or r.get("ff_nickname") or r["team_id"]

        # Pehle sab validate karo — ek bhi galat ho to kuch save nahi hoga
        errors, rows, seen = [], [], set()
        for i, line in enumerate(lines[1:], start=2):
            p = line.split()
            if len(p) < 3:
                errors.append(f"Line {i}: `{line}` — format `<team_id> <rank> <kills> [booyah]`")
                continue
            try:
                team_id = p[0].upper()
                rank = int(p[1]); kills = max(0, int(p[2]))
                booyah = max(0, int(p[3])) if len(p) > 3 else 0
            except ValueError:
                errors.append(f"Line {i}: `{line}` — rank/kills/booyah number hone chahiye")
                continue
            if rank < 1:
                errors.append(f"Line {i}: rank 1 ya zyada hona chahiye")
                continue
            if team_id not in regs:
                errors.append(f"Line {i}: team `{team_id}` registered nahi hai")
                continue
            if team_id in seen:
                errors.append(f"Line {i}: team `{team_id}` do baar diya hai")
                continue
            seen.add(team_id)
            rows.append((team_id, rank, kills, booyah))
        if errors:
            return bot.reply_to(
                message,
                "❌ *Kuch save nahi hua* — pehle ye fix karo:\n\n" + "\n".join(errors[:15]),
                parse_mode="Markdown",
            )

        now = datetime.utcnow()
        out = []
        for team_id, rank, kills, booyah in rows:
            pp = get_placement_points(rank)
            bb = booyah * 5
            total = pp + kills + bb
            tournament_results_col.update_one(
                {"tournament_id": tid, "round_no": round_no, "team_id": team_id},
                {"$set": {
                    "tournament_id": tid, "round_no": round_no, "team_id": team_id,
                    "team_name": regs[team_id], "rank": rank, "kills": kills, "booyah": booyah,
                    "placement_points": pp, "kill_points": kills, "booyah_bonus": bb,
                    "total_points": total, "recorded_at": now,
                }},
                upsert=True,
            )
            out.append((total, f"#{rank} `{team_id}` {regs[team_id]} — {kills}K → *{total}* pts"))
        out.sort(key=lambda x: -x[0])
        bot.reply_to(
            message,
            f"✅ *Round {round_no} — {len(rows)} teams ka result save!*\n\n"
            + "\n".join(o[1] for o in out)
            + f"\n\nLeaderboard: `/tournamentinfo {tid}`",
            parse_mode="Markdown",
        )
        logger.info("Bulk result: tournament=%s round=%s teams=%s", tid, round_no, len(rows))
    except Exception as exc:
        logger.error("cmd_bulk_result error: %s", exc)
        bot.reply_to(message, "❌ Server error. Please try again.")


@bot.message_handler(commands=["setentryfee"])
def cmd_set_entry_fee(message):
    """/setentryfee <tournament_id> <rupees> [coins]
    Free: 0 0 | Only Rupees: 50 | Rupees + Coins: 50 100 | Only Coins: 0 100
    Registration shuru hone ke baad fee badalna mana hai (pehle wale users se alag fee ho jayegi)."""
    if int(message.from_user.id) != ADMIN_ID:
        return
    parts = (message.text or "").split()
    if len(parts) < 3:
        return bot.reply_to(
            message,
            "📋 *Usage:* `/setentryfee <tournament_id> <rupees> [coins]`\n\n"
            "• Free: `/setentryfee t_123 0 0`\n• Only ₹: `/setentryfee t_123 50`\n"
            "• ₹ + Coins: `/setentryfee t_123 50 100`\n• Only Coins: `/setentryfee t_123 0 100`",
            parse_mode="Markdown",
        )
    tid = parts[1]
    try:
        rupees = round(float(parts[2]), 2)
        coins  = int(parts[3]) if len(parts) > 3 else 0
    except ValueError:
        return bot.reply_to(message, "❌ Rupees/coins number hone chahiye.")
    if rupees < 0 or coins < 0 or rupees > 100000 or coins > 10000000:
        return bot.reply_to(message, "❌ Invalid amount.")
    try:
        t = tournaments_col.find_one({"tournament_id": tid, "active": True})
        if not t:
            return bot.reply_to(message, f"❌ Tournament `{tid}` nahi mila.", parse_mode="Markdown")
        regs = tournament_registrations_col.count_documents({"tournament_id": tid, "status": {"$ne": "refunded"}})
        if regs > 0:
            return bot.reply_to(
                message,
                f"⚠️ {regs} registrations ho chuki hain. Ab fee badalne se users ke saath anyay hoga.\n"
                "Pehle `/canceltournament` karke refund do, ya naya tournament banao.",
            )
        tournaments_col.update_one({"tournament_id": tid}, {"$set": {"entry_fee": coins, "entry_fee_rupees": rupees}})
        bot.reply_to(message, f"✅ `{tid}` entry fee set: *{_fee_label({'entry_fee': coins, 'entry_fee_rupees': rupees})}*", parse_mode="Markdown")
    except Exception as exc:
        logger.error("setentryfee error: %s", exc)
        bot.reply_to(message, "❌ Server error.")


@bot.message_handler(commands=["payprize"])
def cmd_pay_prize(message):
    """/payprize <tournament_id> <user_id> <rupees> [note] — winner ke ₹ wallet me prize credit (ek hi baar per user)."""
    if int(message.from_user.id) != ADMIN_ID:
        return
    parts = (message.text or "").split(None, 4)
    if len(parts) < 4:
        return bot.reply_to(message, "📋 *Usage:* `/payprize <tournament_id> <user_id> <rupees> [note]`", parse_mode="Markdown")
    tid = parts[1]
    try:
        uid    = int(parts[2])
        amount = round(float(parts[3]), 2)
    except ValueError:
        return bot.reply_to(message, "❌ user_id/rupees number hone chahiye.")
    note = sanitize_text(parts[4], max_length=100) if len(parts) > 4 else ""
    if amount <= 0 or amount > 100000:
        return bot.reply_to(message, "❌ Amount 0 se zyada aur 1,00,000 se kam hona chahiye.")
    try:
        t = tournaments_col.find_one({"tournament_id": tid}, {"title": 1})
        if not t:
            return bot.reply_to(message, f"❌ Tournament `{tid}` nahi mila.", parse_mode="Markdown")
        reg = tournament_registrations_col.find_one({"tournament_id": tid, "user_id": uid, "status": {"$ne": "refunded"}})
        if not reg:
            return bot.reply_to(message, f"❌ User `{uid}` is tournament me registered nahi hai.", parse_mode="Markdown")
        # Record pehle (unique) — dobara same user ko galti se prize dene se rokta hai; note ke saath alag-alag prize ke liye key me note
        pay_key = f"{tid}:{uid}:{note or 'prize'}"
        try:
            prize_payouts_col.insert_one({
                "_id": f"payprize:{pay_key}", "tournament_id": tid, "user_id": uid,
                "rupees": amount, "note": note, "team_id": reg.get("team_id"), "paid_at": datetime.utcnow(),
                "type": "rupee_prize",
            })
        except pymongo.errors.DuplicateKeyError:
            return bot.reply_to(message, "⚠️ Is user ko is note ke saath prize pehle hi de diya gaya hai.")
        res = users_col.update_one({"user_id": uid}, {"$inc": {"rupees": amount}})
        if res.matched_count == 0:
            prize_payouts_col.delete_one({"_id": f"payprize:{pay_key}"})
            return bot.reply_to(message, "❌ User DB me nahi mila.")
        _invalidate_user_cache(uid)
        try:
            bot.send_message(uid, f"🏆 *Tournament Prize!*\n\n₹{amount:g} aapke wallet me add ho gaya ({t.get('title','Tournament')}).", parse_mode="Markdown")
        except Exception:
            pass
        bot.reply_to(message, f"✅ ₹{amount:g} credited → user `{uid}` ({tid})", parse_mode="Markdown")
        logger.info("Prize paid: tid=%s user=%s rupees=%s", tid, uid, amount)
    except Exception as exc:
        logger.error("payprize error: %s", exc)
        bot.reply_to(message, "❌ Server error.")


@bot.message_handler(commands=["finishtournament"])
def cmd_finish_tournament(message):
    """/finishtournament <tournament_id> — Tournament ko completed mark karo."""
    if int(message.from_user.id) != ADMIN_ID:
        return
    parts = message.text.strip().split()
    if len(parts) < 2:
        return bot.reply_to(
            message,
            "📋 *Usage:* `/finishtournament <tournament_id>`\n\n"
            "Tournament completed mark ho jaayega aur 24 ghante baad users ki list se hat jayega.\n"
            "Turant hatane ke liye: `/finishtournament <id> hide`\n"
            "Winners manually set karne ke liye: `/setwinners <id> ...`\n"
            "IDs: `/listtournaments`",
            parse_mode="Markdown",
        )
    tid = parts[1].strip()
    try:
        t = tournaments_col.find_one({"tournament_id": tid, "active": True})
        if not t:
            return bot.reply_to(message, f"❌ Tournament `{tid}` nahi mila.", parse_mode="Markdown")

        # End any live round
        live_round = tournament_rounds_col.find_one({"tournament_id": tid, "status": "live"})
        if live_round:
            tournament_rounds_col.update_one(
                {"tournament_id": tid, "round_no": int(live_round["round_no"])},
                {"$set": {"status": "completed", "ended_at": datetime.utcnow()}},
            )

        # Mark tournament as completed
        _hide_now = len(parts) > 2 and parts[2].strip().lower() == "hide"
        _fin_set  = {"status": "completed", "completed_at": datetime.utcnow()}
        if _hide_now:
            _fin_set["hidden_from_list"] = True
        tournaments_col.update_one({"tournament_id": tid}, {"$set": _fin_set})

        announce_text = (
            f"🏆 *{t.get('title', 'Tournament')} — Tournament Completed!*\n\n"
            f"🎉 Thanks to all participants! Stay tuned for more tournaments!"
        )

        bot.reply_to(
            message,
            f"✅ *Tournament Finished!*\n\n"
            f"🆔 `{tid}` marked as *completed*.\n"
            + ("👁️ Users ki list se *abhi hata diya gaya*.\n\n" if _hide_now else
               f"⏳ Users ko winners dekhne ke liye ye *{COMPLETED_VISIBLE_HOURS} ghante* list me dikhega, phir apne aap hat jayega.\n"
               f"Abhi hatana ho: `/hidetournament {tid}`\n\n")
            + f"Winners set karne ke liye: `/setwinners {tid} Nick:Reward | Nick:Reward | Nick:Reward`\n"
            f"💰 Coins dene ke liye: `/addcoins <user_id> <amount>`\n"
            f"🏆 Prize (₹ Winnings Wallet) dene ke liye: `/payprize {tid} <user_id> <₹>`",
            parse_mode="Markdown",
        )

        # Announce to all registered participants
        try:
            regs = tournament_registrations_col.find({"tournament_id": tid}, {"user_id": 1})
            for reg in regs:
                try:
                    bot.send_message(reg["user_id"], announce_text, parse_mode="Markdown")
                    time.sleep(0.05)
                except Exception:
                    pass
        except Exception as ann_exc:
            logger.warning("Tournament finish announcement failed: %s", ann_exc)

        logger.info("Admin finished tournament %s", tid)
    except Exception as exc:
        logger.error("cmd_finish_tournament error: %s", exc)
        bot.reply_to(message, "❌ Server error. Please try again.")


@bot.message_handler(commands=["setkillprize"])
def cmd_set_kill_prize(message):
    """/setkillprize <tournament_id> <rupees_per_kill> — leaderboard par kills ke hisab se ₹ dikhao (0 = band)."""
    if int(message.from_user.id) != ADMIN_ID:
        return
    parts = message.text.strip().split()
    if len(parts) < 3:
        return bot.reply_to(
            message,
            "📋 *Usage:* `/setkillprize <tournament_id> <₹ per kill>`\n\n"
            "*Example:* `/setkillprize t_123 7` → 4 kill = ₹28\n"
            "Band karne ke liye: `/setkillprize <id> 0`",
            parse_mode="Markdown",
        )
    tid = parts[1].strip()
    try:
        amt = int(parts[2])
        if amt < 0 or amt > 100000:
            raise ValueError
    except ValueError:
        return bot.reply_to(message, "❌ Amount 0 se 100000 ke beech ek poora number hona chahiye.")
    try:
        res = tournaments_col.update_one({"tournament_id": tid, "active": True}, {"$set": {"kill_prize": amt}})
        if res.matched_count == 0:
            return bot.reply_to(message, f"❌ Tournament `{tid}` nahi mila.", parse_mode="Markdown")
        if amt > 0:
            bot.reply_to(message, f"✅ `{tid}`: ₹{amt} per kill set. Leaderboard par ab kills ke hisab se ₹ dikhega (4 kill = ₹{amt*4}).", parse_mode="Markdown")
        else:
            bot.reply_to(message, f"✅ `{tid}`: per-kill prize band. Leaderboard par points dikhenge.", parse_mode="Markdown")
    except Exception as exc:
        logger.error("cmd_set_kill_prize error: %s", exc)
        bot.reply_to(message, "❌ Server error.")


@bot.message_handler(commands=["hidetournament"])
def cmd_hide_tournament(message):
    """/hidetournament <id> — completed tournament ko users ki list se turant hatao (data safe rehta hai).
    /hidetournament <id> show — wapas dikhao."""
    if int(message.from_user.id) != ADMIN_ID:
        return
    parts = message.text.strip().split()
    if len(parts) < 2:
        return bot.reply_to(message, "📋 Usage: `/hidetournament <tournament_id>`\nWapas dikhane ke liye: `/hidetournament <id> show`", parse_mode="Markdown")
    tid  = parts[1].strip()
    show = len(parts) > 2 and parts[2].strip().lower() == "show"
    try:
        res = tournaments_col.update_one({"tournament_id": tid, "active": True},
                                         {"$set": {"hidden_from_list": not show}})
        if res.matched_count == 0:
            return bot.reply_to(message, f"❌ Tournament `{tid}` nahi mila.", parse_mode="Markdown")
        bot.reply_to(message, f"{'👁️ Wapas dikhega' if show else '🙈 Users ki list se hata diya'}: `{tid}`", parse_mode="Markdown")
    except Exception as exc:
        logger.error("cmd_hide_tournament error: %s", exc)
        bot.reply_to(message, "❌ Server error.")


@bot.message_handler(commands=["setwinners"])
def cmd_set_winners(message):
    """Admin: /setwinners <tournament_id> Nick:Reward | Nick:Reward | Nick:Reward
    Example:
      /setwinners t_123456 ProSniper:2000 coins | TeamAlpha:1500 coins | FastKill:1000 coins
    """
    if int(message.from_user.id) != ADMIN_ID:
        return

    text  = message.text or ""
    parts = text.split(None, 2)
    if len(parts) < 3:
        return bot.reply_to(
            message,
            "📋 *Usage:*\n"
            "`/setwinners <tournament_id> Nick:Reward | Nick:Reward | Nick:Reward`\n\n"
            "*Example:*\n"
            "`/setwinners t_123456 ProSniper:2000 coins | TeamAlpha:1500 coins`\n\n"
            "IDs dekhne ke liye: `/listtournaments`",
            parse_mode="Markdown",
        )

    tid         = parts[1].strip()
    winners_raw = parts[2]

    try:
        t = tournaments_col.find_one({"tournament_id": tid, "active": True})
        if not t:
            return bot.reply_to(
                message,
                f"❌ Tournament `{tid}` nahi mila.\n`/listtournaments` se IDs dekho.",
                parse_mode="Markdown",
            )

        entries = [e.strip() for e in winners_raw.split("|") if e.strip()][:3]
        if not entries:
            return bot.reply_to(message, "❌ Kam se kam 1 winner dena hai.")

        winners_docs = []
        winner_lines = []
        rank_emojis  = ["🥇", "🥈", "🥉"]

        for i, entry in enumerate(entries, 1):
            if ":" in entry:
                nick, reward = entry.split(":", 1)
                nick   = nick.strip()
                reward = reward.strip()
            else:
                nick   = entry.strip()
                reward = "—"
            winners_docs.append({
                "tournament_id": tid,
                "rank":          i,
                "username":      sanitize_text(nick, max_length=60),
                "reward":        sanitize_text(reward, max_length=200),
                "published_at":  datetime.utcnow(),
            })
            winner_lines.append(f"{rank_emojis[i-1]} *#{i} {nick}* — {reward}")

        tournament_winners_col.delete_many({"tournament_id": tid})
        tournament_winners_col.insert_many(winners_docs)

        tournaments_col.update_one({"tournament_id": tid}, {"$set": {"status": "completed", "completed_at": datetime.utcnow()}})

        winners_text = "\n".join(winner_lines)
        bot.reply_to(
            message,
            f"🏆 *Winners Announced!*\n\n"
            f"*{t.get('title', 'Tournament')}* `[{tid}]`\n\n"
            f"{winners_text}\n\n"
            f"✅ Tournament status: *Completed*\n\n"
            f"⚠️ Coins manually dene ke liye:\n`/addcoins <user_id> <amount>`",
            parse_mode="Markdown",
        )
        # Auto-announce to all registered participants
        try:
            regs = tournament_registrations_col.find({"tournament_id": tid}, {"user_id": 1})
            announce_msg = (
                f"🏆 *{t.get('title', 'Tournament')} — Results!*\n\n"
                f"{winners_text}\n\n"
                f"🎉 Congrats to all winners! Stay tuned for more tournaments."
            )
            for reg in regs:
                try:
                    bot.send_message(reg["user_id"], announce_msg, parse_mode="Markdown")
                    time.sleep(0.05)
                except Exception:
                    pass
            logger.info("Tournament results announced to all registered users: %s", tid)
        except Exception as ann_exc:
            logger.warning("Tournament announcement failed: %s", ann_exc)

        logger.info("Admin published winners for tournament: %s", tid)
    except Exception as exc:
        logger.error("cmd_set_winners error: %s", exc)
        bot.reply_to(message, "❌ Server error. Please try again.")


@bot.message_handler(commands=["setroomid"])
def cmd_set_room_id(message):
    """Admin: /setroomid <tournament_id> RoomID | Password
    Example:
      /setroomid t_123456 ABC123 | pass456
    """
    if int(message.from_user.id) != ADMIN_ID:
        return
    text  = message.text or ""
    parts = text.split(None, 2)
    if len(parts) < 3 or "|" not in parts[2]:
        return bot.reply_to(
            message,
            "📋 *Usage:*\n"
            "`/setroomid <tournament_id> RoomID | Password`\n\n"
            "*Example:*\n"
            "`/setroomid t_123456 ABC123 | pass456`\n\n"
            "IDs dekhne ke liye: `/listtournaments`",
            parse_mode="Markdown",
        )
    tid    = parts[1].strip()
    fields = [f.strip() for f in parts[2].split("|", 1)]
    if len(fields) < 2 or not fields[0] or not fields[1]:
        return bot.reply_to(message, "❌ RoomID aur Password dono chahiye.\nExample: `/setroomid t_123456 ABC123 | pass456`", parse_mode="Markdown")

    room_id       = fields[0][:50]
    room_password = fields[1][:50]
    try:
        t = tournaments_col.find_one({"tournament_id": tid, "active": True})
        if not t:
            return bot.reply_to(
                message,
                f"❌ Tournament `{tid}` nahi mila.\n`/listtournaments` se IDs dekho.",
                parse_mode="Markdown",
            )

        tournaments_col.update_one(
            {"tournament_id": tid},
            {"$set": {"room_id": room_id, "room_password": room_password}},
        )
        bot.reply_to(
            message,
            f"✅ *Room Credentials Set!*\n\n"
            f"🏷 *Tournament:* {t.get('title', 'N/A')} `[{tid}]`\n"
            f"🆔 *Room ID:* `{room_id}`\n"
            f"🔑 *Password:* `{room_password}`\n\n"
            f"⚠️ Room details sirf registered users ko match live hone par dikhenge.\n"
            f"Match live karne ke liye:\n"
            f"`/tournamentstatus {tid} match_live`",
            parse_mode="Markdown",
        )
        logger.info("Admin set room credentials for tournament %s: room_id=%s", tid, room_id)
    except Exception as exc:
        logger.error("cmd_set_room_id error: %s", exc)
        bot.reply_to(message, "❌ Server error. Please try again.")


@bot.message_handler(commands=["setroundroom"])
def cmd_set_round_room(message):
    """Admin: /setroundroom <tournament_id> <round_no> RoomID | Password
    Specific round ke liye alag Room ID & Password set karo.
    Example:
      /setroundroom t_123456 2 ABC123 | pass456
    """
    if int(message.from_user.id) != ADMIN_ID:
        return
    text  = message.text or ""
    parts = text.split(None, 3)
    if len(parts) < 4 or "|" not in parts[3]:
        return bot.reply_to(
            message,
            "📋 *Usage:*\n"
            "`/setroundroom <tournament_id> <round_no> RoomID | Password`\n\n"
            "*Example:*\n"
            "`/setroundroom t_123456 2 ABC123 | pass456`\n\n"
            "IDs dekhne ke liye: `/listtournaments`",
            parse_mode="Markdown",
        )
    tid = parts[1].strip()
    try:
        round_no = int(parts[2].strip())
    except ValueError:
        return bot.reply_to(
            message, "❌ Round number valid integer hona chahiye. Example: `2`",
            parse_mode="Markdown",
        )
    fields = [f.strip() for f in parts[3].split("|", 1)]
    if len(fields) < 2 or not fields[0] or not fields[1]:
        return bot.reply_to(message, "❌ RoomID aur Password dono chahiye.", parse_mode="Markdown")

    room_id       = fields[0][:50]
    room_password = fields[1][:50]
    try:
        t = tournaments_col.find_one({"tournament_id": tid, "active": True})
        if not t:
            return bot.reply_to(
                message,
                f"❌ Tournament `{tid}` nahi mila.\n`/listtournaments` se IDs dekho.",
                parse_mode="Markdown",
            )
        total_rounds = int(t.get("total_rounds", 1))
        if round_no < 1 or round_no > total_rounds:
            return bot.reply_to(
                message,
                f"❌ Round number 1 se {total_rounds} ke beech hona chahiye.",
                parse_mode="Markdown",
            )
        tournament_rounds_col.update_one(
            {"tournament_id": tid, "round_no": round_no},
            {"$set": {"room_id": room_id, "room_password": room_password}},
            upsert=True,
        )
        bot.reply_to(
            message,
            f"✅ *Round {round_no} Room Set!*\n\n"
            f"🏷 *Tournament:* {t.get('title', 'N/A')} `[{tid}]`\n"
            f"🔢 *Round:* {round_no}/{total_rounds}\n"
            f"🆔 *Room ID:* `{room_id}`\n"
            f"🔑 *Password:* `{room_password}`\n\n"
            f"ℹ️ Room details registered users ko tab dikhenge jab round live hoga.\n"
            f"Round start karne ke liye: `/startround {tid}`",
            parse_mode="Markdown",
        )
        logger.info(
            "Admin set round room for tournament %s round %d: room_id=%s", tid, round_no, room_id
        )
    except Exception as exc:
        logger.error("cmd_set_round_room error: %s", exc)
        bot.reply_to(message, "❌ Server error. Please try again.")


@bot.message_handler(commands=["settotalrounds"])
def cmd_set_total_rounds(message):
    """Admin: /settotalrounds <tournament_id> <number> — Existing tournament ke total rounds update karo.
    Example:
      /settotalrounds t_123456 3
    """
    if int(message.from_user.id) != ADMIN_ID:
        return
    parts = message.text.split()
    if len(parts) < 3:
        return bot.reply_to(
            message,
            "📋 *Usage:* `/settotalrounds <tournament_id> <rounds>`\n\n"
            "*Example:*\n"
            "`/settotalrounds t_123456 3`\n\n"
            "IDs dekhne ke liye: `/listtournaments`",
            parse_mode="Markdown",
        )
    tid = parts[1].strip()
    try:
        new_rounds = int(parts[2].strip())
    except ValueError:
        return bot.reply_to(message, "❌ Rounds number valid integer hona chahiye. Example: `3`", parse_mode="Markdown")

    if new_rounds < 1 or new_rounds > 20:
        return bot.reply_to(message, "❌ Rounds 1 se 20 ke beech hona chahiye.", parse_mode="Markdown")

    try:
        t = tournaments_col.find_one({"tournament_id": tid, "active": True})
        if not t:
            return bot.reply_to(
                message,
                f"❌ Tournament `{tid}` nahi mila.\n`/listtournaments` se IDs dekho.",
                parse_mode="Markdown",
            )
        old_rounds = int(t.get("total_rounds", 1))
        tournaments_col.update_one(
            {"tournament_id": tid},
            {"$set": {"total_rounds": new_rounds}},
        )
        _invalidate_user_cache_all = lambda: None  # cache clear not needed for tournament update
        bot.reply_to(
            message,
            f"✅ *Total Rounds Updated!*\n\n"
            f"🏷 *Tournament:* {t.get('title', 'N/A')} `[{tid}]`\n"
            f"🔄 *Rounds:* {old_rounds} → *{new_rounds}*\n\n"
            f"Ab `/setroundroom {tid} 1 RoomID | Password` se har round ka room set karo.",
            parse_mode="Markdown",
        )
        logger.info("Admin updated total_rounds for tournament %s: %d → %d", tid, old_rounds, new_rounds)
    except Exception as exc:
        logger.error("cmd_set_total_rounds error: %s", exc)
        bot.reply_to(message, "❌ Server error. Please try again.")


@bot.message_handler(commands=["roundinfo"])
def cmd_round_info(message):
    """Admin: /roundinfo <tournament_id> <round_no> — Specific round ki details dekho.
    Example:
      /roundinfo t_123456 2
    """
    if int(message.from_user.id) != ADMIN_ID:
        return
    parts = message.text.split()
    if len(parts) < 3:
        return bot.reply_to(
            message,
            "📋 *Usage:* `/roundinfo <tournament_id> <round_no>`\n\nExample: `/roundinfo t_123456 2`",
            parse_mode="Markdown",
        )
    tid = parts[1].strip()
    try:
        round_no = int(parts[2].strip())
    except ValueError:
        return bot.reply_to(message, "❌ Round number valid integer hona chahiye.", parse_mode="Markdown")
    try:
        t = tournaments_col.find_one({"tournament_id": tid, "active": True})
        if not t:
            return bot.reply_to(
                message, f"❌ Tournament `{tid}` nahi mila.", parse_mode="Markdown"
            )
        r = tournament_rounds_col.find_one({"tournament_id": tid, "round_no": round_no})
        if not r:
            return bot.reply_to(
                message,
                f"❌ Round {round_no} ka data nahi mila tournament `{tid}` mein.\n"
                f"Tournament mein {t.get('total_rounds', 1)} total rounds hain.",
                parse_mode="Markdown",
            )
        round_status_labels = {"pending": "⏳ Pending", "live": "🔴 Live", "ended": "✅ Ended"}
        rs       = round_status_labels.get(r.get("status", "pending"), r.get("status", ""))
        room_id  = r.get("room_id", "Not set")
        room_pwd = r.get("room_password", "Not set")

        # Results if available
        results_text = ""
        try:
            results = list(
                tournament_results_col.find(
                    {"tournament_id": tid, "round_no": round_no}, {"_id": 0}
                ).sort("rank", 1).limit(10)
            )
            if results:
                results_text = "\n\n🏅 *Round Results (Top 10):*\n"
                for res in results:
                    results_text += (
                        f"  #{res.get('rank','?')} "
                        f"{md_safe(str(res.get('team_name', res.get('username','?'))))} "
                        f"— {res.get('total_points', res.get('kills', 0))} pts\n"
                    )
        except Exception:
            pass

        bot.reply_to(
            message,
            f"📋 *Round {round_no} Info*\n\n"
            f"🏷 *Tournament:* {t.get('title', 'N/A')} `[{tid}]`\n"
            f"🔢 *Round:* {round_no} / {t.get('total_rounds', 1)}\n"
            f"📌 *Status:* {rs}\n"
            f"🆔 *Room ID:* `{room_id}`\n"
            f"🔑 *Password:* `{room_pwd}`"
            f"{results_text}",
            parse_mode="Markdown",
        )
    except Exception as exc:
        logger.error("cmd_round_info error: %s", exc)
        bot.reply_to(message, "❌ Server error. Please try again.")


@bot.message_handler(commands=["canceltournament"])
def cmd_cancel_tournament(message):
    """Admin: /canceltournament <tournament_id> — Tournament cancel karo; paid entry fees auto-refund hoti hain."""
    if int(message.from_user.id) != ADMIN_ID:
        return
    parts = message.text.split()
    if len(parts) < 2:
        return bot.reply_to(
            message,
            "📋 *Usage:* `/canceltournament <tournament_id>`\n\nIDs dekhne ke liye: `/listtournaments`",
            parse_mode="Markdown",
        )
    tid = parts[1].strip()
    try:
        prev = tournaments_col.find_one_and_update(
            {"tournament_id": tid, "active": True},
            {"$set": {"active": False, "status": "completed"}},
            return_document=False,
        )
        if not prev:
            return bot.reply_to(
                message,
                f"❌ Tournament `{tid}` nahi mila ya already inactive hai.\n`/listtournaments` se check karo.",
                parse_mode="Markdown",
            )

        # Refund: sirf tab jab tournament complete nahi hua tha (completed ke baad prize ban chuke hote hain)
        refunded_users = refunded_coins = 0
        refunded_rupees = 0.0
        if prev.get("status") != "completed":
            for reg in list(tournament_registrations_col.find(
                {"tournament_id": tid, "status": {"$ne": "refunded"},
                 "$or": [{"entry_fee_paid": {"$gt": 0}}, {"entry_fee_rupees_paid": {"$gt": 0}}]}
            )):
                # Atomic: har registration sirf ek baar refund hogi
                claimed = tournament_registrations_col.find_one_and_update(
                    {"_id": reg["_id"], "status": {"$ne": "refunded"}},
                    {"$set": {"status": "refunded", "refunded_at": datetime.utcnow()}},
                    return_document=False,
                )
                if not claimed:
                    continue
                fee   = int(claimed.get("entry_fee_paid", 0) or 0)
                fee_r = round(float(claimed.get("entry_fee_rupees_paid", 0) or 0), 2)
                uid = claimed.get("user_id")
                if (fee <= 0 and fee_r <= 0) or not uid:
                    continue
                try:
                    _wf = claimed.get("entry_fee_wallet") or "rupees"
                    if _wf not in ("rupees", "entry_wallet"):
                        _wf = "rupees"
                    users_col.update_one({"user_id": uid}, {"$inc": {"coins": fee, _wf: fee_r}})
                    _invalidate_user_cache(uid)
                    refunded_users += 1
                    refunded_coins += fee
                    refunded_rupees += fee_r
                except Exception as _rexc:
                    logger.error("Cancel refund failed user=%s fee=%s tid=%s: %s", uid, fee, tid, _rexc)
                    tournament_registrations_col.update_one({"_id": reg["_id"]}, {"$set": {"status": "registered"}})
                    continue
                try:
                    _rf = " + ".join(x for x in [f"{fee} coins" if fee > 0 else "", f"₹{fee_r:g}" if fee_r > 0 else ""] if x)
                    bot.send_message(uid, f"🚫 Tournament cancel ho gaya. Aapki entry fee {_rf} wapas kar di gayi hai.")
                except Exception:
                    pass
                time.sleep(0.05)

        bot.reply_to(
            message,
            f"🚫 *Tournament Cancelled!*\n\n"
            f"🆔 `{tid}` deactivate ho gaya.\n"
            f"💸 Refund: {refunded_users} users, {refunded_coins} coins, ₹{refunded_rupees:g}\n"
            f"Naya tournament banane ke liye `/createtournament` use karo.",
            parse_mode="Markdown",
        )
        logger.info("Admin cancelled tournament: %s", tid)
    except Exception as exc:
        logger.error("cmd_cancel_tournament error: %s", exc)
        bot.reply_to(message, "❌ Server error. Please try again.")


@bot.message_handler(commands=["deletetournament"])
def cmd_delete_tournament(message):
    """Admin: /deletetournament <tournament_id> yes
    Sirf COMPLETED (ya cancelled) tournament ko permanently hata deta hai —
    tournament, registrations, rounds, results aur winners sab. Koi REFUND nahi hota.
    (Chalu tournament rokna ho to /canceltournament use karo.)"""
    if int(message.from_user.id) != ADMIN_ID:
        return
    parts = (message.text or "").split()
    if len(parts) < 2:
        return bot.reply_to(
            message,
            "📋 *Usage:* `/deletetournament <tournament_id> yes`\n\n"
            "Sirf completed/cancelled tournament hata sakte ho. *Koi refund nahi hota.*\n"
            "IDs dekhne ke liye: `/listtournaments`",
            parse_mode="Markdown",
        )
    tid = parts[1].strip()
    try:
        t = tournaments_col.find_one({"tournament_id": tid})
        if not t:
            return bot.reply_to(message, f"❌ Tournament `{tid}` nahi mila.", parse_mode="Markdown")
        if t.get("active", True) and t.get("status") != "completed":
            return bot.reply_to(
                message,
                f"⚠️ `{tid}` abhi chalu hai (status: {t.get('status', '?')}).\n"
                f"Pehle `/finishtournament {tid}` (winners ke saath) ya `/canceltournament {tid}` karo, phir delete.",
                parse_mode="Markdown",
            )
        if len(parts) < 3 or parts[2].lower() != "yes":
            reg_n = tournament_registrations_col.count_documents({"tournament_id": tid})
            return bot.reply_to(
                message,
                f"⚠️ *Confirm karo:* `{tid}` ka saara data ({reg_n} registrations, rounds, results, winners) "
                f"permanently delete hoga. *Refund nahi milega.*\n\n"
                f"Pakka karna hai to: `/deletetournament {tid} yes`",
                parse_mode="Markdown",
            )
        regs    = tournament_registrations_col.delete_many({"tournament_id": tid}).deleted_count
        rounds  = tournament_rounds_col.delete_many({"tournament_id": tid}).deleted_count
        results = tournament_results_col.delete_many({"tournament_id": tid}).deleted_count
        wins    = tournament_winners_col.delete_many({"tournament_id": tid}).deleted_count
        tournaments_col.delete_one({"tournament_id": tid})
        bot.reply_to(
            message,
            f"🗑 *Tournament Deleted*\n\n🆔 `{tid}`\n"
            f"Registrations: {regs} | Rounds: {rounds} | Results: {results} | Winners: {wins}\n"
            f"_Koi refund nahi diya gaya._",
            parse_mode="Markdown",
        )
        logger.info("Admin deleted tournament %s (regs=%s rounds=%s results=%s winners=%s)", tid, regs, rounds, results, wins)
    except Exception as exc:
        logger.error("cmd_delete_tournament error: %s", exc)
        bot.reply_to(message, "❌ Server error. Please try again.")


@bot.message_handler(commands=["setprizes"])
def cmd_set_prizes(message):
    """Admin: /setprizes <tournament_id> 1st:Prize | 2nd:Prize | 3rd:Prize
    Example:
      /setprizes t_123456 1st:5000 Coins | 2nd:3000 Coins | 3rd:1000 Coins
    Maximum 3 prizes. Users ko tournament card mein dikhega.
    """
    if int(message.from_user.id) != ADMIN_ID:
        return

    text  = message.text or ""
    parts = text.split(None, 2)
    if len(parts) < 3:
        return bot.reply_to(
            message,
            "📋 *Usage:*\n"
            "`/setprizes <tournament_id> 1st:Prize | 2nd:Prize | 3rd:Prize`\n\n"
            "*Example:*\n"
            "`/setprizes t_123456 1st:5000 Coins | 2nd:3000 Coins | 3rd:1000 Coins`\n\n"
            "IDs dekhne ke liye: `/listtournaments`",
            parse_mode="Markdown",
        )

    tid       = parts[1].strip()
    prizes_raw = parts[2]

    try:
        t = tournaments_col.find_one({"tournament_id": tid, "active": True})
        if not t:
            return bot.reply_to(
                message,
                f"❌ Tournament `{tid}` nahi mila.\n`/listtournaments` se IDs dekho.",
                parse_mode="Markdown",
            )

        rank_map = {"1st": 1, "2nd": 2, "3rd": 3, "1": 1, "2": 2, "3": 3}
        entries  = [e.strip() for e in prizes_raw.split("|") if e.strip()][:3]

        if not entries:
            return bot.reply_to(message, "❌ Kam se kam 1 prize dena hai.")

        prizes_docs = []
        prize_lines = []
        rank_emojis = {1: "🥇", 2: "🥈", 3: "🥉"}
        rank_labels = {1: "1st Place", 2: "2nd Place", 3: "3rd Place"}

        for i, entry in enumerate(entries, 1):
            if ":" in entry:
                rank_str, prize_val = entry.split(":", 1)
                rank_str  = rank_str.strip().lower()
                prize_val = prize_val.strip()
                rank      = rank_map.get(rank_str, i)
            else:
                rank      = i
                prize_val = entry.strip()

            if not prize_val:
                return bot.reply_to(message, f"❌ Prize {i} ka value empty nahi ho sakta.")

            prizes_docs.append({
                "rank":  rank,
                "label": rank_labels.get(rank, f"#{rank}"),
                "prize": sanitize_text(prize_val, max_length=100),
            })
            prize_lines.append(f"{rank_emojis.get(rank,'🏅')} *{rank_labels.get(rank,f'#{rank}')}:* {prize_val}")

        # Sort by rank
        prizes_docs.sort(key=lambda x: x["rank"])

        tournaments_col.update_one(
            {"tournament_id": tid},
            {"$set": {"prizes": prizes_docs}},
        )

        prizes_text = "\n".join(prize_lines)
        bot.reply_to(
            message,
            f"✅ *Prizes Updated!*\n\n"
            f"🏆 *{t.get('title', 'Tournament')}* `[{tid}]`\n\n"
            f"{prizes_text}\n\n"
            f"_Yeh prizes ab tournament card mein users ko dikhenge._",
            parse_mode="Markdown",
        )
        logger.info("Admin set prizes for tournament %s: %s", tid, prizes_docs)
    except Exception as exc:
        logger.error("cmd_set_prizes error: %s", exc)
        bot.reply_to(message, "❌ Server error. Please try again.")


@bot.message_handler(commands=["listtournaments"])
def cmd_list_tournaments(message):
    """Admin: /listtournaments — Saare active tournaments aur unke IDs dekho."""
    if int(message.from_user.id) != ADMIN_ID:
        return
    try:
        all_t = list(tournaments_col.find({"active": True}, {"_id": 0}).sort("created_at", -1))
        if not all_t:
            return bot.reply_to(
                message,
                "📋 Koi active tournament nahi hai.\nNaya banane ke liye `/createtournament` use karo.",
                parse_mode="Markdown",
            )

        status_labels = {
            "coming_soon":         "🔜 Coming Soon",
            "registration_open":   "✅ Open",
            "registration_closed": "🔒 Closed",
            "match_live":          "🔴 Live",
            "completed":           "🏆 Done",
        }
        lines = [f"📋 *Active Tournaments ({len(all_t)}/{MAX_TOURNAMENTS})*\n"]
        for t in all_t:
            tid    = t.get("tournament_id", "?")
            title  = t.get("title", "Untitled")
            status = status_labels.get(t.get("status", ""), t.get("status", ""))
            try:
                reg_cnt = tournament_registrations_col.count_documents({"tournament_id": tid})
            except Exception:
                reg_cnt = 0
            total_rounds  = int(t.get("total_rounds", 1))
            current_round = int(t.get("current_round", 0))
            rounds_str    = f"{current_round}/{total_rounds} rounds"
            lines.append(
                f"🏆 *{title}*\n"
                f"   ID: `{tid}`\n"
                f"   Status: {status}  |  👥 {reg_cnt} registered\n"
                f"   🔁 {rounds_str}"
            )

        lines.append(
            "\n*Commands:*\n"
            "• `/tournamentinfo <id>` — Full details + rounds\n"
            "• `/tournamentstatus <id> <status>` — Status change\n"
            "• `/setroomid <id> RoomID | Pass` — Room set (all rounds)\n"
            "• `/setroundroom <id> <round_no> RoomID | Pass` — Per-round room\n"
            "• `/roundinfo <id> <round_no>` — Round details\n"
            "• `/setwinners <id> Nick:Reward | ...` — Winners\n"
            "• `/tournamentregs <id>` — Registered players\n"
            "• `/canceltournament <id>` — Cancel"
        )
        bot.reply_to(message, "\n\n".join(lines), parse_mode="Markdown")
    except Exception as exc:
        logger.error("cmd_list_tournaments error: %s", exc)
        bot.reply_to(message, "❌ Server error. Please try again.")


# ============================================================
# PREMIUM MEMBERSHIP BOT COMMANDS
# ============================================================

@bot.message_handler(commands=["setpremium"])
def cmd_set_premium(message):
    """Admin: /setpremium <user_id> <days> [plan]
    Example:
      /setpremium 123456789 30
      /setpremium 123456789 30 monthly
    """
    if int(message.from_user.id) != ADMIN_ID:
        return

    text  = message.text or ""
    parts = text.split()
    if len(parts) < 3:
        return bot.reply_to(
            message,
            "📋 *Usage:*\n`/setpremium <user_id> <days> [plan]`\n\n"
            "*Plans:* `weekly` (7d ₹29) | `monthly` (30d ₹79) | `quarterly` (90d ₹199)\n\n"
            "*Example:*\n`/setpremium 123456789 30 monthly`",
            parse_mode="Markdown",
        )

    try:
        raw_uid = parts[1].strip()
        target_uid = int(raw_uid)
        days       = int(parts[2].strip())
        plan       = parts[3].strip().lower() if len(parts) > 3 else "monthly"
    except (ValueError, IndexError):
        return bot.reply_to(
            message,
            "❌ *Invalid format.*\n\n"
            "Correct usage:\n`/setpremium <user_id> <days> [plan]`\n\n"
            "Example:\n`/setpremium 6613528513 30 monthly`",
            parse_mode="Markdown"
        )

    if days <= 0 or days > 3650:
        return bot.reply_to(message, "❌ Days must be between 1 and 3650.")

    if plan not in ("weekly", "monthly", "quarterly"):
        plan = "monthly"

    # Search by int OR string user_id (handles MongoDB field type mismatch)
    target_user = users_col.find_one(
        {"$or": [{"user_id": target_uid}, {"user_id": str(target_uid)}]},
        {"user_id": 1, "username": 1, "first_name": 1}
    )
    if not target_user:
        return bot.reply_to(
            message,
            f"❌ User `{target_uid}` not found in database.\n\n"
            f"Make sure the user has started the bot at least once.",
            parse_mode="Markdown"
        )

    # Use the actual stored user_id field for update (preserves field type)
    stored_uid = target_user.get("user_id", target_uid)

    expiry_dt = datetime.utcnow() + timedelta(days=days)

    users_col.update_one(
        {"user_id": stored_uid},
        {"$set": {
            "premium":         True,
            "premium_expiry":  expiry_dt,
            "premium_plan":    plan,
            "premium_set_by":  ADMIN_ID,
            "premium_set_at":  datetime.utcnow(),
        }},
    )
    _invalidate_user_cache(target_uid)

    display_name = target_user.get("first_name") or target_user.get("username") or str(target_uid)
    plan_info    = PREMIUM_PLANS.get(plan, {"label": plan.capitalize()})
    bot.reply_to(
        message,
        f"✅ *Premium Activated!*\n\n"
        f"👤 *User:* {md_safe(display_name)} (`{target_uid}`)\n"
        f"👑 *Plan:* {plan_info['label']}\n"
        f"📅 *Expires:* {expiry_dt.strftime('%d %b %Y')} ({days} days)\n\n"
        f"*Benefits Unlocked:*\n"
        f"• 🎯 Task reward +25% bonus\n"
        f"• 📺 Ads: 10 coins/ad (2x)\n"
        f"• 🎡 Spin: 15 spins/day (3x)\n"
        f"• 💸 Withdrawal minimum: 10,000 coins\n"
        f"• 👥 Referrals needed: 2 (instead of 5)",
        parse_mode="Markdown",
    )

    # Notify user in DM
    try:
        bot.send_message(
            target_uid,
            f"🎉 *Congratulations! Premium Activated!*\n\n"
            f"👑 *Plan:* {plan_info['label']}\n"
            f"📅 *Valid till:* {expiry_dt.strftime('%d %b %Y')}\n\n"
            f"*Your benefits:*\n"
            f"• 🎯 Task reward +25% bonus\n"
            f"• 📺 Watch ads: 10 coins (2x normal)\n"
            f"• 🎡 Spin wheel: 15 spins/day\n"
            f"• 💸 Withdraw from 10,000 coins\n"
            f"• 👥 Only 2 referrals needed\n\n"
            f"App kholo aur enjoy karo! 🚀",
            parse_mode="Markdown",
        )
    except Exception:
        pass

    logger.info("Admin set premium for user %s: %s days (%s)", target_uid, days, plan)


@bot.message_handler(commands=["removepremium"])
def cmd_remove_premium(message):
    """Admin: /removepremium <user_id>"""
    if int(message.from_user.id) != ADMIN_ID:
        return

    text  = message.text or ""
    parts = text.split()
    if len(parts) < 2:
        return bot.reply_to(message, "📋 *Usage:* `/removepremium <user_id>`", parse_mode="Markdown")

    try:
        target_uid = int(parts[1])
    except ValueError:
        return bot.reply_to(message, "❌ Invalid user ID.")

    target_user = users_col.find_one({"user_id": target_uid}, {"username": 1, "first_name": 1, "premium": 1})
    if not target_user:
        return bot.reply_to(message, f"❌ User `{target_uid}` not found.", parse_mode="Markdown")

    if not target_user.get("premium"):
        return bot.reply_to(message, f"⚠️ User `{target_uid}` already has no premium.", parse_mode="Markdown")

    users_col.update_one(
        {"user_id": target_uid},
        {"$set": {"premium": False, "premium_expiry": None}},
    )
    _invalidate_user_cache(target_uid)

    display_name = target_user.get("first_name") or target_user.get("username") or str(target_uid)
    bot.reply_to(
        message,
        f"✅ Premium removed for *{md_safe(display_name)}* (`{target_uid}`).",
        parse_mode="Markdown",
    )

    try:
        bot.send_message(
            target_uid,
            "⚠️ Aapki *Premium Membership* expire/remove ho gayi hai.\n\n"
            "Premium benefits ab available nahi hain.\n"
            "Admin se contact karo renewal ke liye.",
            parse_mode="Markdown",
        )
    except Exception:
        pass

    logger.info("Admin removed premium for user %s", target_uid)


@bot.message_handler(commands=["premium"])
def cmd_premium_status(message):
    """User: /premium — Premium status aur benefits dekho."""
    if is_group_chat(message):
        return

    user_id    = message.from_user.id
    prem_info  = get_premium_info(user_id)
    user       = users_col.find_one({"user_id": user_id}, {"first_name": 1})
    first_name = (user.get("first_name") or "User") if user else "User"

    if prem_info.get("premium"):
        plan      = prem_info.get("plan", "Standard").capitalize()
        expiry    = prem_info.get("expiry", "N/A")
        days_left = prem_info.get("days_left", 0)
        bot.reply_to(
            message,
            f"👑 *Premium Active — {md_safe(first_name)}!*\n\n"
            f"📦 *Plan:* {plan}\n"
            f"📅 *Expires:* {expiry} ({days_left} days left)\n\n"
            f"*Your Premium Benefits:*\n"
            f"• 🎯 Task reward: +25% bonus coins\n"
            f"• 📺 Watch ads: 10 coins/ad (2x normal)\n"
            f"• 🎡 Spin wheel: 15 spins/day (3x normal)\n"
            f"• 💸 Withdraw from: 10,000 coins (normal: 25,000)\n"
            f"• 👥 Referrals needed: 2 (normal: 5)\n\n"
            f"_Enjoy your premium benefits! 🚀_",
            parse_mode="Markdown",
        )
    else:
        bot.reply_to(
            message,
            f"❌ *No Premium Membership*\n\n"
            f"Premium ke saath milega:\n"
            f"• 🎯 Task reward +25% bonus\n"
            f"• 📺 Ads: 10 coins/ad (2x)\n"
            f"• 🎡 Spin: 15 spins/day (3x)\n"
            f"• 💸 Withdraw from 10,000 coins\n"
            f"• 👥 Sirf 2 referrals chahiye\n\n"
            f"_Premium ke liye admin se contact karo!_",
            parse_mode="Markdown",
        )





# ============================================================
# ₹ RUPEE WALLET — Admin Bot Commands
# ============================================================

@bot.message_handler(commands=["addrupees"])
def cmd_add_rupees(message):
    """/addrupees <user_id> <amount> — user ke ENTRY WALLET me add (sirf tournament fee; withdraw nahi hota)."""
    if int(message.from_user.id) != ADMIN_ID:
        return
    parts = message.text.strip().split()
    if len(parts) < 3:
        return bot.reply_to(message, "Usage: /addrupees <user_id> <amount>\nExample: /addrupees 123456 50.00\n(Entry Wallet me jata hai — withdraw nahi hota. Winnings ke liye /addwinnings)")
    try:
        target_id = int(parts[1])
        amount    = round(float(parts[2]), 2)
        if not math.isfinite(amount) or amount <= 0:
            raise ValueError
    except ValueError:
        return bot.reply_to(message, "❌ Invalid user ID or amount.")
    _res = users_col.update_one(
        {"user_id": target_id},
        {"$inc": {"entry_wallet": amount}},
        upsert=False,
    )
    if _res.matched_count == 0:
        return bot.reply_to(message, f"❌ User {target_id} database me nahi mila.")
    _invalidate_user_cache(target_id)
    try:
        bot.send_message(target_id, f"🎟️ *₹{amount:.2f} added* to your Entry Wallet!\n\nYou can use it for tournament entry fees (it cannot be withdrawn).", parse_mode="Markdown")
    except Exception:
        pass
    bot.reply_to(message, f"✅ ₹{amount:.2f} → user {target_id} ke *Entry Wallet* me add.", parse_mode="Markdown")
    logger.info("Admin added ₹%s to ENTRY wallet of user %s", amount, target_id)


@bot.message_handler(commands=["addwinnings"])
def cmd_add_winnings(message):
    """/addwinnings <user_id> <amount> — WINNINGS WALLET me add (UPI withdraw ho sakta hai). Prize ke liye /payprize better hai."""
    if int(message.from_user.id) != ADMIN_ID:
        return
    parts = message.text.strip().split()
    if len(parts) < 3:
        return bot.reply_to(message, "Usage: /addwinnings <user_id> <amount>")
    try:
        target_id = int(parts[1])
        amount    = round(float(parts[2]), 2)
        if not math.isfinite(amount) or amount <= 0:
            raise ValueError
    except ValueError:
        return bot.reply_to(message, "❌ Invalid user ID or amount.")
    _res = users_col.update_one({"user_id": target_id}, {"$inc": {"rupees": amount}})
    if _res.matched_count == 0:
        return bot.reply_to(message, f"❌ User {target_id} database me nahi mila.")
    _invalidate_user_cache(target_id)
    try:
        bot.send_message(target_id, f"🏆 *₹{amount:.2f} added* to your Winnings Wallet!", parse_mode="Markdown")
    except Exception:
        pass
    bot.reply_to(message, f"✅ ₹{amount:.2f} → user {target_id} ke *Winnings Wallet* me add.", parse_mode="Markdown")
    logger.info("Admin added ₹%s to WINNINGS wallet of user %s", amount, target_id)


@bot.message_handler(commands=["deductrupees"])
def cmd_deduct_rupees(message):
    """/deductrupees <user_id> <amount> [entry] — default Winnings Wallet se, 'entry' likhne par Entry Wallet se."""
    if int(message.from_user.id) != ADMIN_ID:
        return
    parts = message.text.strip().split()
    if len(parts) < 3:
        return bot.reply_to(message, "Usage: /deductrupees <user_id> <amount> [entry]\nExample: /deductrupees 123456 10.00 (Winnings se)\n/deductrupees 123456 10.00 entry (Entry Wallet se)")
    _wfield = "entry_wallet" if len(parts) > 3 and parts[3].lower() == "entry" else "rupees"
    try:
        target_id = int(parts[1])
        amount    = round(float(parts[2]), 2)
        if not math.isfinite(amount) or amount <= 0:
            raise ValueError
    except ValueError:
        return bot.reply_to(message, "❌ Invalid user ID or amount.")
    # Atomic: balance se zyada deduct nahi hoga (negative balance nahi banega)
    result = users_col.find_one_and_update(
        {"user_id": target_id, _wfield: {"$gte": amount}},
        {"$inc": {_wfield: -amount}},
        return_document=True,
    )
    if not result:
        _u = users_col.find_one({"user_id": target_id}, {_wfield: 1})
        if not _u:
            return bot.reply_to(message, f"❌ User {target_id} not found.")
        return bot.reply_to(message, f"❌ Balance kam hai (₹{float(_u.get(_wfield, 0) or 0):.2f}). Itna deduct nahi ho sakta.")
    _invalidate_user_cache(target_id)
    new_bal = round(float(result.get(_wfield, 0) or 0), 2)
    bot.reply_to(message, f"✅ ₹{amount:.2f} deducted from user {target_id}. New balance: ₹{max(0, new_bal):.2f}")
    logger.info("Admin deducted ₹%s rupees from user %s", amount, target_id)


@bot.message_handler(commands=["rupeebalance"])
def cmd_rupee_balance(message):
    """/rupeebalance <user_id>"""
    if int(message.from_user.id) != ADMIN_ID:
        return
    parts = message.text.strip().split()
    if len(parts) < 2:
        return bot.reply_to(message, "Usage: /rupeebalance <user_id>")
    try:
        target_id = int(parts[1])
    except ValueError:
        return bot.reply_to(message, "❌ Invalid user ID.")
    user = users_col.find_one({"user_id": target_id}, {"rupees": 1, "entry_wallet": 1, "coins": 1, "username": 1})
    if not user:
        return bot.reply_to(message, f"❌ User {target_id} not found.")
    bot.reply_to(
        message,
        f"💰 *User {target_id}* (@{md_safe(user.get('username') or 'N/A')})\n"
        f"🪙 Coins: `{user.get('coins', 0)}`\n"
        f"🎟️ Entry Wallet: `₹{round(float(user.get('entry_wallet', 0.0) or 0.0), 2):.2f}`\n"
        f"🏆 Winnings Wallet: `₹{round(float(user.get('rupees', 0.0) or 0.0), 2):.2f}`",
        parse_mode="Markdown",
    )


@bot.message_handler(commands=["approverupee"])
def cmd_approve_rupee(message):
    """/approverupee <user_id> — Approve pending rupee withdrawal."""
    if int(message.from_user.id) != ADMIN_ID:
        return
    parts = message.text.strip().split()
    if len(parts) < 2:
        return bot.reply_to(message, "Usage: /approverupee <user_id>")
    try:
        target_id = int(parts[1])
    except ValueError:
        return bot.reply_to(message, "❌ Invalid user ID.")
    wd = rupee_withdrawals_col.find_one({"user_id": target_id, "status": "Pending ⏳"})
    if not wd:
        return bot.reply_to(message, f"❌ No pending rupee withdrawal for user {target_id}.")
    rupee_withdrawals_col.update_one(
        {"_id": wd["_id"]},
        {"$set": {"status": "Approved ✅", "approved_at": datetime.utcnow().isoformat()}},
    )
    try:
        bot.send_message(
            target_id,
            f"✅ *Rupee Withdrawal Approved!*\n\n"
            f"Amount: *₹{wd.get('amount', 0):.2f}*\n"
            f"Method: {wd.get('method', 'UPI').upper()}\n\n"
            f"Payment will be processed soon. 🎉",
            parse_mode="Markdown",
        )
    except Exception:
        pass
    bot.reply_to(message, f"✅ Rupee withdrawal of ₹{wd.get('amount', 0):.2f} approved for user {target_id}.")
    logger.info("Admin approved rupee withdrawal for user %s: ₹%s", target_id, wd.get("amount"))


@bot.message_handler(commands=["rejectrupee"])
def cmd_reject_rupee(message):
    """/rejectrupee <user_id> [reason]"""
    if int(message.from_user.id) != ADMIN_ID:
        return
    parts = message.text.strip().split(None, 2)
    if len(parts) < 2:
        return bot.reply_to(message, "Usage: /rejectrupee <user_id> [reason]")
    try:
        target_id = int(parts[1])
    except ValueError:
        return bot.reply_to(message, "❌ Invalid user ID.")
    reason = parts[2] if len(parts) > 2 else "Admin rejected the request."
    # Atomic status flip — prevents double-rejection/double-refund under concurrent calls
    wd = rupee_withdrawals_col.find_one_and_update(
        {"user_id": target_id, "status": "Pending ⏳"},
        {"$set": {"status": "Rejected ❌", "rejected_at": datetime.utcnow().isoformat(), "reject_reason": reason}},
        return_document=False,  # returns OLD doc (with amount) before update
    )
    if not wd:
        return bot.reply_to(message, f"❌ No pending rupee withdrawal for user {target_id}.")
    # Refund after atomic status flip (idempotent: only happens once)
    users_col.update_one({"user_id": target_id}, {"$inc": {"rupees": wd.get("amount", 0)}})
    _invalidate_user_cache(target_id)
    try:
        bot.send_message(
            target_id,
            f"❌ *Rupee Withdrawal Rejected*\n\n"
            f"Amount: ₹{wd.get('amount', 0):.2f} has been *refunded* to your wallet.\n"
            f"Reason: {reason}",
            parse_mode="Markdown",
        )
    except Exception:
        pass
    bot.reply_to(message, f"✅ Rupee withdrawal rejected & ₹{wd.get('amount', 0):.2f} refunded to user {target_id}.")
    logger.info("Admin rejected rupee withdrawal for user %s: ₹%s", target_id, wd.get("amount"))


# ============================================================
# 💎 VIP TASK MANAGEMENT — Admin Bot Commands
# ============================================================

@bot.message_handler(commands=["addviptask"])
def cmd_add_vip_task(message):
    """
    /addviptask <task_id> <reward_coins> <task title>
    Example: /addviptask join_channel 50 Join our official channel
    """
    if int(message.from_user.id) != ADMIN_ID:
        return
    parts = message.text.strip().split(None, 3)
    if len(parts) < 4:
        bot.reply_to(
            message,
            "❌ *Usage:*\n`/addviptask <task_id> <coins> <title> | <link>`\n\n"
            "*Example:*\n`/addviptask join_channel 50 Join our official channel | https://t.me/chatdotern`\n"
            "_Link optional hai. Link ho to claim se pehle user ko wo kholna padega._",
            parse_mode="Markdown",
        )
        return

    task_id = sanitize_text(parts[1]).strip().lower()
    try:
        reward = int(parts[2])
        if reward <= 0:
            raise ValueError
    except ValueError:
        bot.reply_to(message, "❌ Reward coins must be a positive number.")
        return
    title_raw = parts[3]
    task_url  = ""
    if "|" in title_raw:
        title_raw, _, _u = title_raw.rpartition("|")
        task_url = _u.strip()
        if task_url and not re.match(r"^https?://[^\s]+$", task_url):
            bot.reply_to(message, "❌ Link http:// ya https:// se shuru hona chahiye.")
            return
    title = sanitize_text(title_raw, max_length=200).strip()

    if not task_id or not title:
        bot.reply_to(message, "❌ task_id aur title dono required hain.")
        return

    try:
        task_doc = {
            "task_id":    task_id,
            "title":      title,
            "reward":      reward,
            "active":      True,
            "updated_at": datetime.utcnow().isoformat(),
        }
        if task_url:
            task_doc["url"] = task_url
        existing = vip_tasks_col.find_one({"task_id": task_id}, {"active": 1, "_id": 0})
        if existing and existing.get("active", True):
            bot.reply_to(message, f"❌ VIP task `{task_id}` already exists!", parse_mode="Markdown")
            return

        # /delviptask deactivates the document instead of deleting it. Reuse
        # that inactive document so the unique task_id index does not block
        # recreating the same ID.
        if existing:
            vip_tasks_col.update_one(
                {"task_id": task_id},
                {
                    "$set": task_doc,
                    "$unset": {"deactivated_at": "", **({} if task_url else {"url": ""})},
                },
            )
            action_label = "re-activated"
        else:
            task_doc["created_at"] = datetime.utcnow().isoformat()
            vip_tasks_col.insert_one(task_doc)
            action_label = "added"

        bot.reply_to(
            message,
            f"✅ *VIP Task {action_label.title()}!*\n\n"
            f"🆔 ID: `{task_id}`\n"
            f"📌 Title: {md_safe(title)}\n"
            f"🪙 Reward: {reward} coins\n"
            f"{'🔗 Link: ' + md_safe(task_url) + chr(10) if task_url else ''}\n"
            f"_Ab premium users ise claim kar sakte hain._",
            parse_mode="Markdown",
        )
        logger.info("Admin added VIP task: %s (%s coins)", task_id, reward)
    except Exception as exc:
        logger.error("cmd_add_vip_task error: %s", exc)
        bot.reply_to(message, "❌ Server error. Please try again.")


@bot.message_handler(commands=["delviptask"])
def cmd_del_vip_task(message):
    """/delviptask <task_id>"""
    if int(message.from_user.id) != ADMIN_ID:
        return
    parts = message.text.strip().split()
    if len(parts) < 2:
        bot.reply_to(message, "❌ Usage: `/delviptask <task_id>`", parse_mode="Markdown")
        return
    task_id = sanitize_text(parts[1]).strip().lower()
    try:
        result = vip_tasks_col.update_one(
            {"task_id": task_id},
            {"$set": {"active": False, "deactivated_at": datetime.utcnow().isoformat()}},
        )
        if result.matched_count:
            bot.reply_to(message, f"✅ VIP task `{task_id}` deactivated.", parse_mode="Markdown")
        else:
            bot.reply_to(message, f"❌ VIP task `{task_id}` not found.", parse_mode="Markdown")
    except Exception as exc:
        logger.error("cmd_del_vip_task error: %s", exc)
        bot.reply_to(message, "❌ Server error.")


@bot.message_handler(commands=["listviptasks"])
def cmd_list_vip_tasks(message):
    """/listviptasks — All active VIP tasks."""
    if int(message.from_user.id) != ADMIN_ID:
        return
    try:
        tasks = list(vip_tasks_col.find({"active": True}, {"_id": 0}))
        if not tasks:
            bot.reply_to(message, "📋 No active VIP tasks. Use /addviptask to create one.")
            return
        lines = ["💎 *Active VIP Tasks:*\n"]
        for t in tasks:
            url_part = f"\n  🔗 {t['url']}" if t.get("url") else ""
            lines.append(f"• `{t['task_id']}` — {t['title']} (+{t.get('reward', 0)} 🪙){url_part}")
        bot.reply_to(message, "\n".join(lines), parse_mode="Markdown")
    except Exception as exc:
        logger.error("cmd_list_vip_tasks error: %s", exc)
        bot.reply_to(message, "❌ Server error.")

# ============================================================
# SCREENSHOT / PHOTO HANDLER — Payment proof forwarding
# ============================================================

@bot.message_handler(content_types=["photo"])
def handle_photo(message):
    """When a user sends a photo, forward it to admin as payment proof."""
    if is_group_chat(message):
        return

    # BUG FIX: admin's own broadcast photos (caption starting with
    # "/broadcast", handled by broadcast_photo() above) were also matching
    # this generic handler — since telebot fires every matching handler, the
    # admin's broadcast image was getting forwarded back to the admin as a
    # fake "payment screenshot from admin". Skip it here, it's already
    # handled.
    if int(message.from_user.id) == ADMIN_ID and (message.caption or "").strip().startswith("/broadcast"):
        return

    user_id   = message.from_user.id
    username  = message.from_user.first_name or "User"
    caption   = message.caption or ""

    # Forward photo to admin with user details
    try:
        file_id   = message.photo[-1].file_id   # highest resolution
        prem_info = get_premium_info(user_id)
        status    = "👑 PREMIUM ACTIVE" if prem_info.get("premium") else "❌ Not Premium"

        admin_caption = (
            f"📸 *Payment Screenshot Received*\n\n"
            f"👤 User: {md_safe(username)} (`{user_id}`)\n"
            f"💬 Caption: {caption or '—'}\n"
            f"📦 Premium Status: {status}\n\n"
            f"✅ To activate:\n"
            f"`/setpremium {user_id} 30 monthly`"
        )
        bot.send_photo(
            ADMIN_ID,
            file_id,
            caption=admin_caption,
            parse_mode="Markdown"
        )
    except Exception as e:
        logger.error("handle_photo forward error: %s", e)

    # Acknowledge user
    bot.reply_to(
        message,
        "✅ *Screenshot received!*\n\n"
        "Your payment proof has been forwarded to the admin.\n"
        "⏳ Premium will be activated within *10–30 minutes*.\n\n"
        "_Thank you for your patience!_",
        parse_mode="Markdown"
    )


# ============================================================
# BOT POLLING THREAD
# ============================================================

def run_bot() -> None:
    instance_id = f"{os.getenv('RENDER_INSTANCE_ID') or os.getenv('HOSTNAME') or os.getpid()}-{int(time.time())}"
    logger.info("Starting Telegram bot polling worker: %s", instance_id)
    while True:
        if not acquire_bot_polling_lock(instance_id):
            logger.warning("Another bot polling instance is already active. Retrying in 30s...")
            time.sleep(30)
            continue
        stop_event = threading.Event()
        Thread(target=refresh_bot_polling_lock, args=(instance_id, stop_event), daemon=True).start()
        try:
            try:
                bot.remove_webhook()
            except Exception as webhook_exc:
                logger.warning("Could not remove webhook before polling: %s", webhook_exc)
            # ── Register bot commands in Telegram menu ──
            try:
                # User-facing commands (visible to everyone)
                user_commands = [
                    types.BotCommand("start",   "🚀 Start the bot"),
                    types.BotCommand("balance", "💰 Check your balance"),
                    types.BotCommand("premium", "👑 Premium status & benefits"),
                    types.BotCommand("redeem",  "🎟 Redeem a promo code"),
                ]
                bot.set_my_commands(
                    user_commands,
                    scope=types.BotCommandScopeDefault()
                )

                # Admin-only commands (visible only to admin in their chat)
                admin_commands = user_commands + [
                    types.BotCommand("stats",            "📊 Bot stats"),
                    types.BotCommand("monetag",          "💵 Monetag earnings"),
                    types.BotCommand("setpremium",       "👑 Activate premium for user"),
                    types.BotCommand("removepremium",    "❌ Remove premium from user"),
                    types.BotCommand("listtournaments",        "📋 List all tournaments"),
                    types.BotCommand("createtournament",       "➕ Create tournament"),
                    types.BotCommand("startround",             "▶️ Start next round"),
                    types.BotCommand("endround",               "⏹ End current round"),
                    types.BotCommand("nextround",              "⏩ End + Start next round"),
                    types.BotCommand("addresult",              "📝 Add team round result"),
                    types.BotCommand("tournamentstatus",       "📊 Tournament status"),
                    types.BotCommand("roundinfo",              "📋 Round info & results"),
                    types.BotCommand("finishtournament",       "🏁 Finish & declare winners"),
                    types.BotCommand("hidetournament",         "🙈 Hide completed tournament"),
                    types.BotCommand("setkillprize",           "💰 Set ₹ per kill (leaderboard)"),
                    types.BotCommand("canceltournament",       "🚫 Cancel tournament"),
                    types.BotCommand("deletetournament",       "🗑 Delete finished tournament"),
                    types.BotCommand("setprizes",              "🏆 Set tournament prizes"),
                    types.BotCommand("broadcast",        "📢 Broadcast message to all users"),
                    types.BotCommand("addpromtask",       "✅ Add a promo task"),
                    types.BotCommand("delpromtask",       "🗑 Delete a promo task"),
                    types.BotCommand("resetdevice",      "🔄 Reset user device lock"),
                    types.BotCommand("block",            "🚫 Block a user"),
                    types.BotCommand("unblock",          "✅ Unblock a user"),
                    types.BotCommand("addcoins",         "💰 Add coins to user"),
                    types.BotCommand("createpromo",      "🎟 Create promo code"),
                    types.BotCommand("deletepromo",      "🗑 Delete promo code"),
                    types.BotCommand("server_stats",     "⚡ Cache & server stats"),
                    types.BotCommand("cache_clear",      "🗑 Flush all in-memory caches"),
                ]
                bot.set_my_commands(
                    admin_commands,
                    scope=types.BotCommandScopeChat(chat_id=ADMIN_ID)
                )
                logger.info("Bot commands registered successfully.")
            except Exception as cmd_exc:
                logger.warning("Could not set bot commands: %s", cmd_exc)
            # allowed_updates explicitly set: warna Telegram purani setting yaad rakhta hai
            # aur inline buttons (callback_query) ke updates bot tak aate hi nahi.
            bot.polling(none_stop=True, interval=1, timeout=20,
                        allowed_updates=["message", "callback_query"])
        except Exception as exc:
            error_text = str(exc)
            if "409" in error_text or "Conflict" in error_text or "getUpdates" in error_text:
                logger.error("Telegram polling conflict detected. Retrying in 60s: %s", exc)
                time.sleep(60)
            else:
                logger.error("Bot polling crashed: %s. Restarting in 5s...", exc)
                time.sleep(5)
        finally:
            stop_event.set()
            release_bot_polling_lock(instance_id)


def acquire_bot_polling_lock(instance_id: str, lease_seconds: int = 90) -> bool:
    now        = datetime.utcnow()
    expires_at = now + timedelta(seconds=lease_seconds)
    try:
        lock = config_col.find_one_and_update(
            {
                "_id": "bot_polling_lock",
                "$or": [
                    {"expires_at": {"$lte": now}},
                    {"instance_id": instance_id},
                    {"expires_at": {"$exists": False}},
                ],
            },
            {"$set": {"instance_id": instance_id, "expires_at": expires_at, "updated_at": now.isoformat()}},
            upsert=True,
            return_document=pymongo.ReturnDocument.AFTER,
        )
        return bool(lock and lock.get("instance_id") == instance_id)
    except pymongo.errors.DuplicateKeyError:
        return False
    except Exception as exc:
        logger.error("Bot polling lock acquire failed: %s", exc)
        return False


def refresh_bot_polling_lock(instance_id: str, stop_event: threading.Event, lease_seconds: int = 90) -> None:
    while not stop_event.wait(30):
        now = datetime.utcnow()
        try:
            config_col.update_one(
                {"_id": "bot_polling_lock", "instance_id": instance_id},
                {"$set": {"expires_at": now + timedelta(seconds=lease_seconds), "updated_at": now.isoformat()}},
            )
        except Exception as exc:
            logger.warning("Bot polling lock refresh failed: %s", exc)


def release_bot_polling_lock(instance_id: str) -> None:
    try:
        config_col.delete_one({"_id": "bot_polling_lock", "instance_id": instance_id})
    except Exception as exc:
        logger.warning("Bot polling lock release failed: %s", exc)


# ============================================================
# UPTIME PING
# ============================================================

def uptime_ping() -> None:
    if not RENDER_URL:
        return
    while True:
        try:
            req_lib.get(RENDER_URL, timeout=10)
            logger.debug("Uptime ping sent.")
        except Exception as exc:
            logger.warning("Uptime ping failed: %s", exc)
        time.sleep(600)


# ============================================================
# ENTRY POINT
# ============================================================

# BUG FIX #1: Background threads ko Flask app load hote hi start karo.
# Pehle sirf `if __name__ == "__main__"` mein tha — Gunicorn se run karne
# par __name__ = "main" hota hai, isliye threads kabhi start nahi hote the.
# Ab ye function Gunicorn aur direct python dono mein kaam karega.
#
# SAFETY: Gunicorn multi-worker mein har worker apna process hai, isliye
# per-process lock kaafi hai. Lekin agar preload=True ho toh fork ke baad
# dono workers module-level code run karte hain — _bg_started flag
# prevents double-start within the same process.
_bg_started       = False
_bg_started_lock  = threading.Lock()

def _start_background_threads() -> None:
    global _bg_started
    with _bg_started_lock:
        if _bg_started:
            logger.info("Background threads already running in this process — skipping.")
            return
        _bg_started = True
    Thread(target=run_bot,                    daemon=True, name="bot-polling").start()
    Thread(target=uptime_ping,                daemon=True, name="uptime-ping").start()
    Thread(target=refresh_leaderboard_loop,   daemon=True, name="lb-refresh").start()
    Thread(target=_cleanup_rate_cache,        daemon=True, name="rate-cache-gc").start()
    Thread(target=_cleanup_security_caches,   daemon=True, name="security-gc").start()
    Thread(target=reminder_loop,              daemon=True, name="reminders").start()
    logger.info("Background threads started (pid=%s).", os.getpid())

_start_background_threads()

if __name__ == "__main__":
    port = int(os.getenv("PORT", 5000))
    logger.info("Starting Flask on port %s...", port)
    app.run(host="0.0.0.0", port=port)
