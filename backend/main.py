import os
import re
import time
import json
import hmac
import base64
import asyncio
import hashlib
import sqlite3
import pathlib
import urllib.request
import urllib.parse
from functools import lru_cache
from typing import Optional, Dict, Any
import edge_tts
from fastapi import FastAPI, HTTPException, Header, Request
from fastapi.responses import Response, JSONResponse
from fastapi.middleware.cors import CORSMiddleware
from pydantic import BaseModel

BASE_DIR = pathlib.Path(__file__).resolve().parent
DATA_DIR = BASE_DIR / "data"
DATA_DIR.mkdir(parents=True, exist_ok=True)
TTS_CACHE_DIR = DATA_DIR / "tts_cache"
TTS_CACHE_DIR.mkdir(parents=True, exist_ok=True)
DB_PATH = DATA_DIR / "cet_cloud.db"

SECRET_KEY = os.environ.get("CET_JWT_SECRET", "change-me-in-production-cet-studio").encode("utf-8")
ADMIN_USERNAME = os.environ.get("CET_ADMIN_USER", "ppday").strip().lower()
TTS_PUBLIC = os.environ.get("CET_TTS_PUBLIC", "0").strip() in ("1", "true", "yes")
TOKEN_TTL_SEC = 30 * 86400  # 30 days

app = FastAPI(title="CET-4 & CET-6 Cloud Sync & Multi-User Isolation API", version="2.0.0")

app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"],
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
)

def get_db():
    conn = sqlite3.connect(str(DB_PATH), timeout=15.0, check_same_thread=False)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA journal_mode=WAL;")
    conn.execute("PRAGMA synchronous=NORMAL;")
    return conn

def init_db():
    conn = get_db()
    with conn:
        conn.execute("""
            CREATE TABLE IF NOT EXISTS users (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                username TEXT UNIQUE NOT NULL,
                nickname TEXT NOT NULL,
                password_hash TEXT NOT NULL,
                default_exam TEXT NOT NULL DEFAULT 'cet4',
                created_at INTEGER NOT NULL,
                last_login_at INTEGER NOT NULL
            );
        """)
        conn.execute("""
            CREATE TABLE IF NOT EXISTS user_stores (
                user_id INTEGER NOT NULL,
                exam_type TEXT NOT NULL,
                store_json TEXT NOT NULL,
                updated_at INTEGER NOT NULL,
                PRIMARY KEY (user_id, exam_type),
                FOREIGN KEY (user_id) REFERENCES users(id) ON DELETE CASCADE
            );
        """)
    conn.close()

init_db()

def empty_store() -> Dict[str, Any]:
    return {
        "answers": {},
        "wrong": {},
        "vocab": [],
        "drafts": {},
        "selfScores": {},
        "checkedMap": {},
        "theme": "light",
        "sbCollapsed": False,
        "marks": {}
    }

def sanitize_store(raw: Any) -> Dict[str, Any]:
    base = empty_store()
    if not isinstance(raw, dict):
        return base
    if isinstance(raw.get("answers"), dict):
        base["answers"] = raw["answers"]
    if isinstance(raw.get("wrong"), dict):
        base["wrong"] = raw["wrong"]
    if isinstance(raw.get("vocab"), list):
        base["vocab"] = raw["vocab"][:2000]
    if isinstance(raw.get("drafts"), dict):
        base["drafts"] = raw["drafts"]
    if isinstance(raw.get("selfScores"), dict):
        base["selfScores"] = raw["selfScores"]
    if isinstance(raw.get("checkedMap"), dict):
        base["checkedMap"] = raw["checkedMap"]
    if raw.get("theme") in ("light", "dark"):
        base["theme"] = raw["theme"]
    if isinstance(raw.get("sbCollapsed"), bool):
        base["sbCollapsed"] = raw["sbCollapsed"]
    if isinstance(raw.get("marks"), dict):
        clean_marks = {}
        for qk, qv in list(raw["marks"].items())[:3000]:
            if not isinstance(qk, str) or len(qk) > 40 or not isinstance(qv, dict):
                continue
            entry = {}
            for sk, arr in list(qv.items())[:30]:
                if not isinstance(sk, str):
                    continue
                if sk not in ("s", "A", "B", "C", "D") and not re.fullmatch(r"p(?:[A-Z]|\d{1,2})", sk):
                    continue
                if isinstance(arr, list):
                    nums = sorted({int(x) for x in arr if isinstance(x, int) and not isinstance(x, bool) and 0 <= x <= 800})[:200]
                    if nums:
                        entry[sk] = nums
            if entry:
                clean_marks[qk] = entry
        base["marks"] = clean_marks
    return base

def merge_two_stores(cloud: Dict[str, Any], incoming: Dict[str, Any]) -> Dict[str, Any]:
    c = sanitize_store(cloud)
    inc = sanitize_store(incoming)
    out = empty_store()

    # 1. Merge answers by timestamp 't'
    ans = dict(c["answers"])
    for k, v in inc["answers"].items():
        if not isinstance(v, dict):
            continue
        old = ans.get(k)
        if not old or (v.get("t", 0) >= old.get("t", 0)):
            ans[k] = v
    out["answers"] = ans

    # 2. Merge checkedMap
    chk = dict(c["checkedMap"])
    for k, v in inc["checkedMap"].items():
        if v:
            chk[k] = True
    out["checkedMap"] = chk

    # 3. Merge wrong book
    w = dict(c["wrong"])
    for k, v in inc["wrong"].items():
        if isinstance(v, dict):
            w[k] = v
    # Clean up if answer was later corrected
    for k in list(w.keys()):
        if ans.get(k) and ans[k].get("ok") is True:
            pass
    out["wrong"] = w

    # 4. Merge vocab (deduplicate by lowercase word, preserving newest/richest entry)
    vocab_map = {}
    vocab_order = []
    for item in (inc["vocab"] + c["vocab"]):
        if not isinstance(item, dict):
            continue
        word_key = str(item.get("word") or "").strip().lower()
        if not word_key:
            continue
        if word_key not in vocab_map:
            vocab_map[word_key] = item
            vocab_order.append(word_key)
        else:
            existing = vocab_map[word_key]
            if not existing.get("note") and item.get("note"):
                existing["note"] = item["note"]
            if (not existing.get("meaning") or "正在" in str(existing.get("meaning"))) and item.get("meaning"):
                existing["meaning"] = item["meaning"]
    out["vocab"] = [vocab_map[k] for k in vocab_order][:2000]

    # 5. Merge drafts (keep non-empty, prefer incoming if non-empty)
    drafts = dict(c["drafts"])
    for k, v in inc["drafts"].items():
        if v and str(v).strip():
            drafts[k] = str(v)
    out["drafts"] = drafts

    # 6. Merge selfScores
    scores = dict(c["selfScores"])
    scores.update(inc["selfScores"])
    out["selfScores"] = scores

    out["theme"] = inc.get("theme") or c.get("theme") or "light"
    out["sbCollapsed"] = bool(inc.get("sbCollapsed", c.get("sbCollapsed", False)))
    merged_marks = dict(c.get("marks", {}))
    for mk, mv in inc.get("marks", {}).items():
        if isinstance(mv, dict):
            merged_marks[mk] = {**merged_marks.get(mk, {}), **mv}
    out["marks"] = merged_marks
    return out

def hash_password(password: str, salt: Optional[str] = None) -> str:
    if not salt:
        salt = base64.urlsafe_b64encode(os.urandom(16)).decode("ascii").rstrip("=")
    dk = hashlib.pbkdf2_hmac("sha256", password.encode("utf-8"), salt.encode("utf-8"), 100000)
    return f"{salt}${base64.urlsafe_b64encode(dk).decode('ascii').rstrip('=')}"

def verify_password(password: str, stored_hash: str) -> bool:
    try:
        salt, _ = stored_hash.split("$", 1)
        return hmac.compare_digest(hash_password(password, salt), stored_hash)
    except Exception:
        return False

def sign_token(user_id: int, username: str) -> str:
    payload = {
        "uid": user_id,
        "sub": username,
        "exp": int(time.time()) + TOKEN_TTL_SEC
    }
    raw = base64.urlsafe_b64encode(json.dumps(payload, separators=(",", ":")).encode("utf-8")).decode("ascii").rstrip("=")
    sig = hmac.new(SECRET_KEY, raw.encode("ascii"), hashlib.sha256).digest()
    sig_b64 = base64.urlsafe_b64encode(sig).decode("ascii").rstrip("=")
    return f"{raw}.{sig_b64}"

def verify_token(token: str) -> Dict[str, Any]:
    try:
        raw, sig_b64 = token.split(".", 1)
        expected_sig = hmac.new(SECRET_KEY, raw.encode("ascii"), hashlib.sha256).digest()
        expected_b64 = base64.urlsafe_b64encode(expected_sig).decode("ascii").rstrip("=")
        if not hmac.compare_digest(sig_b64, expected_b64):
            raise ValueError("Invalid signature")
        pad = "=" * ((4 - len(raw) % 4) % 4)
        payload = json.loads(base64.urlsafe_b64decode(raw + pad).decode("utf-8"))
        if payload.get("exp", 0) < int(time.time()):
            raise ValueError("Token expired")
        return payload
    except Exception as e:
        raise HTTPException(status_code=401, detail="登录状态已过期或无效，请重新登录")

def get_current_user(authorization: Optional[str] = Header(None)) -> sqlite3.Row:
    if not authorization or not authorization.lower().startswith("bearer "):
        raise HTTPException(status_code=401, detail="未登录或缺少认证令牌")
    token = authorization.split(" ", 1)[1].strip()
    payload = verify_token(token)
    conn = get_db()
    try:
        row = conn.execute("SELECT * FROM users WHERE id = ?", (payload["uid"],)).fetchone()
        if not row:
            raise HTTPException(status_code=401, detail="账号不存在")
        return row
    finally:
        conn.close()

def load_user_stores(conn: sqlite3.Connection, user_id: int) -> Dict[str, Dict[str, Any]]:
    rows = conn.execute("SELECT exam_type, store_json, updated_at FROM user_stores WHERE user_id = ?", (user_id,)).fetchall()
    result = {"cet4": empty_store(), "cet6": empty_store()}
    for r in rows:
        et = r["exam_type"]
        if et in ("cet4", "cet6"):
            try:
                st = sanitize_store(json.loads(r["store_json"]))
                st["_updatedAt"] = r["updated_at"]
                result[et] = st
            except Exception:
                pass
    return result

def save_user_store(conn: sqlite3.Connection, user_id: int, exam_type: str, store_obj: Dict[str, Any]) -> int:
    now_ms = int(time.time() * 1000)
    clean = sanitize_store(store_obj)
    conn.execute("""
        INSERT INTO user_stores (user_id, exam_type, store_json, updated_at)
        VALUES (?, ?, ?, ?)
        ON CONFLICT(user_id, exam_type) DO UPDATE SET
            store_json = excluded.store_json,
            updated_at = excluded.updated_at
    """, (user_id, exam_type, json.dumps(clean, ensure_ascii=False, separators=(",", ":")), now_ms))
    return now_ms

class AuthRequest(BaseModel):
    username: str
    password: str
    nickname: Optional[str] = None
    defaultExam: Optional[str] = "cet4"
    mergeGuest: Optional[bool] = True
    guestStores: Optional[Dict[str, Any]] = None

class SyncRequest(BaseModel):
    exam: Optional[str] = None
    examType: Optional[str] = None
    store: Dict[str, Any]
    defaultExam: Optional[str] = None
    mode: Optional[str] = "save"

@app.get("/api/cet/health")
def health():
    return {"ok": True, "service": "cet-api", "ts": int(time.time())}

_PUBLIC_STATS_CACHE: Dict[str, Any] = {"ts": 0.0, "data": None}
PUBLIC_STATS_TTL_SEC = 60.0

_ONLINE_CLIENTS: Dict[str, float] = {}
ONLINE_TTL_SEC = 120.0


def _extract_token_username(authorization: Optional[str]) -> Optional[str]:
    if not authorization or not authorization.lower().startswith("bearer "):
        return None
    token = authorization.split(" ", 1)[1].strip()
    if not token:
        return None
    try:
        payload = verify_token(token)
        return str(payload.get("sub") or "").strip().lower()
    except Exception:
        return None


def _update_online_presence(cid: str = "", leave: bool = False) -> int:
    now = time.time()
    expired = [k for k, ts in _ONLINE_CLIENTS.items() if (now - ts) > ONLINE_TTL_SEC]
    for k in expired:
        _ONLINE_CLIENTS.pop(k, None)
    clean_cid = (cid or "").strip()[:64]
    if clean_cid:
        if leave:
            _ONLINE_CLIENTS.pop(clean_cid, None)
        else:
            _ONLINE_CLIENTS[clean_cid] = now
    return len(_ONLINE_CLIENTS)


@app.get("/api/cet/presence/ping")
def presence_ping(cid: str = "", leave: int = 0, authorization: Optional[str] = Header(None)):
    online_cnt = _update_online_presence(cid, leave=bool(leave))
    if _extract_token_username(authorization) == ADMIN_USERNAME:
        return JSONResponse(
            content={"ok": True, "onlineCount": online_cnt},
            headers={"Cache-Control": "no-store"},
        )
    return JSONResponse(content={"ok": True}, headers={"Cache-Control": "no-store"})

@app.get("/api/cet/stats/public")
def public_stats():
    now = time.time()
    cached = _PUBLIC_STATS_CACHE.get("data")
    if cached is not None and (now - _PUBLIC_STATS_CACHE.get("ts", 0.0)) < PUBLIC_STATS_TTL_SEC:
        return JSONResponse(content=cached, headers={"Cache-Control": "public, max-age=60"})

    conn = get_db()
    try:
        u_cnt = conn.execute("SELECT COUNT(*) AS c FROM users").fetchone()["c"]
        rows = conn.execute("SELECT store_json FROM user_stores").fetchall()
        total_ans = 0
        total_vocab = 0
        for r in rows:
            try:
                st = json.loads(r["store_json"])
                total_ans += len(st.get("answers") or {})
                total_vocab += len(st.get("vocab") or [])
            except Exception:
                pass
        data = {
            "ok": True,
            "cet4Papers": 46,
            "cet6Papers": 46,
            "totalPapers": 92,
            "totalQuestions": 5060,
            "totalPdfs": 146,
            "registeredUsers": u_cnt,
            "cloudAnsweredCount": total_ans,
            "cloudVocabCount": total_vocab
        }
        _PUBLIC_STATS_CACHE["data"] = data
        _PUBLIC_STATS_CACHE["ts"] = time.time()
        return JSONResponse(content=data, headers={"Cache-Control": "public, max-age=60"})
    finally:
        conn.close()

@app.post("/api/cet/auth/register")
def register(req: AuthRequest):
    uname = (req.username or "").strip().lower()
    pwd = (req.password or "").strip()
    if len(uname) < 3 or len(uname) > 50:
        raise HTTPException(status_code=400, detail="账号长度需在 3～50 个字符之间（支持字母、数字、学号或邮箱）")
    if len(pwd) < 4 or len(pwd) > 64:
        raise HTTPException(status_code=400, detail="密码长度需在 4～64 个字符之间")
    nick = (req.nickname or "").strip() or uname.split("@")[0]
    def_exam = req.defaultExam if req.defaultExam in ("cet4", "cet6") else "cet4"
    now_ms = int(time.time() * 1000)

    conn = get_db()
    try:
        existing = conn.execute("SELECT id FROM users WHERE username = ?", (uname,)).fetchone()
        if existing:
            raise HTTPException(status_code=409, detail="该账号已被注册，请直接登录或更换账号名")

        pw_hash = hash_password(pwd)
        with conn:
            cur = conn.execute("""
                INSERT INTO users (username, nickname, password_hash, default_exam, created_at, last_login_at)
                VALUES (?, ?, ?, ?, ?, ?)
            """, (uname, nick[:32], pw_hash, def_exam, now_ms, now_ms))
            uid = cur.lastrowid

            guest_c4 = (req.guestStores or {}).get("cet4") if isinstance(req.guestStores, dict) else None
            guest_c6 = (req.guestStores or {}).get("cet6") if isinstance(req.guestStores, dict) else None
            save_user_store(conn, uid, "cet4", guest_c4 if guest_c4 else empty_store())
            save_user_store(conn, uid, "cet6", guest_c6 if guest_c6 else empty_store())

        stores = load_user_stores(conn, uid)
        token = sign_token(uid, uname)
        return {
            "ok": True,
            "token": token,
            "user": {
                "id": uid,
                "username": uname,
                "nickname": nick[:32],
                "defaultExam": def_exam,
                "createdAt": now_ms
            },
            "stores": stores
        }
    finally:
        conn.close()

@app.post("/api/cet/auth/login")
def login(req: AuthRequest):
    uname = (req.username or "").strip().lower()
    pwd = (req.password or "").strip()
    if not uname or not pwd:
        raise HTTPException(status_code=400, detail="请输入账号和密码")

    conn = get_db()
    try:
        row = conn.execute("SELECT * FROM users WHERE username = ?", (uname,)).fetchone()
        if not row or not verify_password(pwd, row["password_hash"]):
            raise HTTPException(status_code=401, detail="账号或密码错误，请重试")

        uid = row["id"]
        now_ms = int(time.time() * 1000)
        stores = load_user_stores(conn, uid)

        with conn:
            conn.execute("UPDATE users SET last_login_at = ? WHERE id = ?", (now_ms, uid))
            if req.mergeGuest and isinstance(req.guestStores, dict):
                for et in ("cet4", "cet6"):
                    g_st = req.guestStores.get(et)
                    if isinstance(g_st, dict) and (g_st.get("answers") or g_st.get("vocab") or g_st.get("drafts")):
                        merged = merge_two_stores(stores[et], g_st)
                        save_user_store(conn, uid, et, merged)
                        stores[et] = merged

        token = sign_token(uid, uname)
        return {
            "ok": True,
            "token": token,
            "user": {
                "id": uid,
                "username": row["username"],
                "nickname": row["nickname"],
                "defaultExam": row["default_exam"],
                "createdAt": row["created_at"]
            },
            "stores": stores
        }
    finally:
        conn.close()

@app.get("/api/cet/auth/me")
def get_me( authorization: Optional[str] = Header(None)):
    row = get_current_user(authorization)
    conn = get_db()
    try:
        stores = load_user_stores(conn, row["id"])
        return {
            "ok": True,
            "user": {
                "id": row["id"],
                "username": row["username"],
                "nickname": row["nickname"],
                "defaultExam": row["default_exam"],
                "createdAt": row["created_at"]
            },
            "stores": stores
        }
    finally:
        conn.close()

@app.post("/api/cet/auth/logout")
def logout():
    return {"ok": True}

@app.get("/api/cet/sync")
def pull_sync(exam: Optional[str] = None, authorization: Optional[str] = Header(None)):
    row = get_current_user(authorization)
    conn = get_db()
    try:
        stores = load_user_stores(conn, row["id"])
        if exam in ("cet4", "cet6"):
            return {"ok": True, "exam": exam, "store": stores[exam]}
        return {"ok": True, "stores": stores}
    finally:
        conn.close()

@app.put("/api/cet/sync")
def push_sync(req: SyncRequest, authorization: Optional[str] = Header(None)):
    row = get_current_user(authorization)
    raw_exam = req.exam or req.examType
    et = raw_exam if raw_exam in ("cet4", "cet6") else "cet4"
    uid = row["id"]

    conn = get_db()
    try:
        stores = load_user_stores(conn, uid)
        if req.mode == "merge":
            final_store = merge_two_stores(stores[et], req.store)
        else:
            final_store = sanitize_store(req.store)

        with conn:
            ts = save_user_store(conn, uid, et, final_store)
            if req.defaultExam in ("cet4", "cet6"):
                conn.execute("UPDATE users SET default_exam = ? WHERE id = ?", (req.defaultExam, uid))

        final_store["_updatedAt"] = ts
        return {
            "ok": True,
            "exam": et,
            "updatedAt": ts,
            "store": final_store
        }
    finally:
        conn.close()


@lru_cache(maxsize=4096)
def _cached_google_translate(q_clean: str) -> Dict[str, Any]:
    ua = "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 Chrome/124.0 Safari/537.36"
    trans_sent = ""
    dict_pos = ""
    is_short_word = (len(q_clean.split()) <= 2 and len(q_clean) <= 32)

    # Engine 1 (Fastest ~0.18s): Google translate.googleapis.com gtx (returns both translation & word POS)
    try:
        u1 = (
            "https://translate.googleapis.com/translate_a/single"
            "?client=gtx&sl=en&tl=zh-CN&dt=t&dt=bd&q="
            + urllib.parse.quote(q_clean)
        )
        req1 = urllib.request.Request(u1, headers={"User-Agent": ua})
        with urllib.request.urlopen(req1, timeout=2.5) as r1:
            data = json.loads(r1.read().decode("utf-8"))
        trans_sent = "".join(x[0] for x in (data[0] or []) if x and x[0])
        if is_short_word and len(data) > 1 and isinstance(data[1], list):
            pos_parts = []
            for block in data[1][:4]:
                if isinstance(block, list) and len(block) >= 2 and isinstance(block[1], list):
                    prefix = (str(block[0]) + ". ") if block[0] else ""
                    pos_parts.append(prefix + "，".join(str(w) for w in block[1][:4]))
            if pos_parts:
                dict_pos = "；".join(pos_parts)
    except Exception:
        pass

    # Engine 2 (Fallback): Google clients5 dict-chrome-ex (only if Engine 1 failed)
    if not trans_sent:
        try:
            u2 = (
                "https://clients5.google.com/translate_a/t?client=dict-chrome-ex&sl=en&tl=zh-CN&q="
                + urllib.parse.quote(q_clean)
            )
            req2 = urllib.request.Request(u2, headers={"User-Agent": ua})
            with urllib.request.urlopen(req2, timeout=3.0) as r2:
                d2 = json.loads(r2.read().decode("utf-8"))
                if isinstance(d2, list) and d2:
                    if isinstance(d2[0], str):
                        trans_sent = "".join(str(x) for x in d2)
                    elif isinstance(d2[0], list):
                        trans_sent = "".join(str(x[0]) for x in d2 if x)
                elif isinstance(d2, dict):
                    sentences = d2.get("sentences") or []
                    trans_sent = "".join(s.get("trans", "") for s in sentences if isinstance(s, dict))
        except Exception:
            pass

    # Engine 3: Youdao jsonapi_s (ONLY when Google failed, OR short single word still missing POS definitions)
    if (not trans_sent) or (is_short_word and not dict_pos):
        try:
            u3 = (
                "https://dict.youdao.com/jsonapi_s?doctype=json&jsonversion=4&q="
                + urllib.parse.quote(q_clean)
            )
            req3 = urllib.request.Request(u3, headers={"User-Agent": ua})
            with urllib.request.urlopen(req3, timeout=2.5) as r3:
                d3 = json.loads(r3.read().decode("utf-8"))
                if not trans_sent and isinstance(d3.get("fanyi"), dict):
                    trans_sent = d3["fanyi"].get("tran") or ""
                ec_words = ((d3.get("ec") or {}).get("word") or [])
                if isinstance(ec_words, dict):
                    ec_words = [ec_words]
                if ec_words and isinstance(ec_words[0], dict):
                    trs = ec_words[0].get("trs") or []
                    pos_list = []
                    for t_item in trs[:4]:
                        if isinstance(t_item, dict) and t_item.get("tran"):
                            pos_prefix = (t_item.get("pos") + " ") if t_item.get("pos") else ""
                            pos_list.append(pos_prefix + t_item["tran"])
                    if pos_list:
                        dict_pos = "；".join(pos_list)
                        if not trans_sent:
                            trans_sent = pos_list[0]
        except Exception:
            pass

    if not trans_sent:
        raise ValueError("All translation engines returned empty")

    return {
        "ok": True,
        "trans": trans_sent,
        "dict": dict_pos,
    }


@app.get("/api/cet/translate")
def translate_proxy(q: str = ""):
    q_clean = (q or "").strip()[:1200]
    if not q_clean:
        return JSONResponse(content={"ok": False, "trans": "", "dict": ""}, headers={"Cache-Control": "no-store"})
    try:
        res = _cached_google_translate(q_clean)
        return JSONResponse(content=res, headers={"Cache-Control": "public, max-age=86400"})
    except Exception as e:
        return JSONResponse(content={"ok": False, "trans": "", "dict": "", "error": str(e)}, headers={"Cache-Control": "no-store"})


_TTS_SEM: Optional[asyncio.Semaphore] = None


def _prune_tts_cache_if_needed(max_files: int = 4000, remove_count: int = 500):
    try:
        files = list(TTS_CACHE_DIR.glob("*.mp3"))
        if len(files) > max_files:
            files.sort(key=lambda p: p.stat().st_mtime)
            for old_file in files[:remove_count]:
                old_file.unlink(missing_ok=True)
    except Exception:
        pass


@app.get("/api/cet/tts")
async def tts_proxy(q: str = "", authorization: Optional[str] = Header(None)):
    global _TTS_SEM
    user = get_current_user(authorization)
    if not TTS_PUBLIC and (user["username"] or "").strip().lower() != ADMIN_USERNAME:
        raise HTTPException(status_code=403, detail="当前朗读接口仅对管理员账号开放（可通过环境变量 CET_TTS_PUBLIC=1 全员开启）")

    q_clean = (q or "").strip()[:1500]
    if not q_clean:
        raise HTTPException(status_code=400, detail="Missing q")

    cache_key = hashlib.sha256(q_clean.encode("utf-8")).hexdigest()[:32]
    cache_file = TTS_CACHE_DIR / f"{cache_key}.mp3"
    if cache_file.exists() and cache_file.stat().st_size > 200:
        return Response(
            content=cache_file.read_bytes(),
            media_type="audio/mpeg",
            headers={
                "Cache-Control": "private, max-age=2592000",
                "Access-Control-Allow-Origin": "*",
            },
        )

    if _TTS_SEM is None:
        _TTS_SEM = asyncio.Semaphore(4)

    try:
        async with _TTS_SEM:
            comm = edge_tts.Communicate(q_clean, "en-US-AriaNeural")
            chunks = []
            async for chunk in comm.stream():
                if chunk["type"] == "audio":
                    chunks.append(chunk["data"])
            audio_bytes = b"".join(chunks)
        if len(audio_bytes) < 200:
            raise ValueError("Empty edge-tts stream")
        try:
            cache_file.write_bytes(audio_bytes)
            if os.urandom(1)[0] < 8:
                _prune_tts_cache_if_needed()
        except Exception:
            pass
        return Response(
            content=audio_bytes,
            media_type="audio/mpeg",
            headers={
                "Cache-Control": "private, max-age=2592000",
                "Access-Control-Allow-Origin": "*",
            },
        )
    except Exception as e:
        # Fallback to Youdao for short words if edge-tts ever fails
        try:
            yd_url = "https://dict.youdao.com/dictvoice?audio=" + urllib.parse.quote(q_clean[:120]) + "&type=2"
            req1 = urllib.request.Request(
                yd_url,
                headers={"User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) Chrome/124.0"},
            )
            with urllib.request.urlopen(req1, timeout=5) as r1:
                body = r1.read()
                if len(body) > 200:
                    return Response(
                        content=body,
                        media_type="audio/mpeg",
                        headers={"Cache-Control": "public, max-age=604800", "Access-Control-Allow-Origin": "*"},
                    )
        except Exception:
            pass
        raise HTTPException(status_code=502, detail=str(e))

