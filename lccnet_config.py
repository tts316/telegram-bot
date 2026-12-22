# -*- coding: utf-8 -*-
"""全域學管（lccnet）設定的唯一權威來源。

2026-08-26 起，所有需要登入學管系統／呼叫學管 API 的專案，帳號、密碼、
待辦 API Token 與連結位置一律讀這裡，不再各自維護 user.md。
維護入口是 CAAC 名單分派系統主控台的「設定 → 全域設定（內部）」「設定 → 全域設定（外部）」兩個分頁。

設計決定（2026-08-26 與使用者確認）
------------------------------------
* **獨立資料庫**：`lccnet_config`，掛在既有的 `lcc-kpi-sys:asia-east1:lcc-kpi-pg`
  執行個體下（KPI／履歷／採購／職福／CAAC 都已經共用這台）。不寄生在任何一個
  系統的專屬 DB 裡，語意乾淨，且 CAAC 停用也不影響其他系統。
* **不加密**：既然要開放給 6+ 個系統讀，Fernet 金鑰就得跟著散布到每個系統的
  部署環境，同步成本高、實質安全效益低（金鑰散得跟密碼一樣廣）。改為明文存放，
  防線是「DB 帳號權限 ＋ Cloud SQL 網路隔離」——比照 user.md 本來就是明文的做法。
  唯讀權限透過 `lccnet_config_reader` 角色授予，各系統只能 SELECT，
  只有 CAAC 主控台的 `caac_app` 能寫。
* **user.md 降級為開發參考**：`D:\\AI-SYS\\user.md` 不再是執行時的來源，
  只留給新程式開發時本機試接用。詳見各專案規格書。
* **各系統 PG 資料庫帳密另存獨立表 `db_credentials`**（2026-11-02 使用者裁示：
  統一入口供本機維運工具／排程衛兵連各系統 DB，且讀取權限收窄）。不放 settings 表，
  因為 `lccnet_config_reader` 成員很廣；此表只有角色 `db_secrets_reader`（僅 sentinel_app）
  能讀、caac_app（擁有者）能寫。建置見 `pg/lccnet_config_db_credentials.sql`。
  清單 `PG_DATABASES`，讀 `get_pg_credentials()`、寫 `set_pg_credentials()`。

用法
----
    import lccnet_config
    acc, pwd = lccnet_config.get_credentials()
    token = lccnet_config.get_todo_token()

讀取有程序內快取（2026-12-10 主機效能維運派工：共用資料庫每天被連約 1 萬次）：
第一次讀就把整張 settings（或 db_credentials）讀回記憶體，5 分鐘內再讀不連資料庫，
所以**主控台改了設定，其他程序最多 5 分鐘才生效**（同一個程序內 set() 會立刻更新快取）。
過期重讀失敗時沿用舊值並印一行原因（1 分鐘後再試）；從沒讀成功過就照常拋錯，
不默默回空值。密碼只放記憶體，不寫檔、不印出。要重讀時有傳 conn 就用它，
沒傳才自己開一條短連線（讀完即關）。連線參數走環境變數，見 `_conn_kwargs()`。
"""
import os
import sys
import threading
import time

import psycopg2

CONNECTION_NAME = "lcc-kpi-sys:asia-east1:lcc-kpi-pg"
DB_NAME = "lccnet_config"

# settings 表的 key 常數——各系統一律用這些常數，不要各自寫字串字面值。
KEY_ACCOUNT = "lcc_account"
KEY_PASSWORD = "lcc_password"
KEY_TODO_TOKEN = "lcc_todo_token"
KEY_BASE_URL = "lcc_base_url"
KEY_TODO_API_URL = "lcc_todo_api_url"

# 2026-09-02 新增：跨系統排程失敗的 Telegram 通知（比照 CAAC 自己的
# telegram_notify.py 機制，但存放位置刻意分開，見下方兩個 getter 的說明）。
KEY_TELEGRAM_BOT_TOKEN = "telegram_bot_token"
KEY_TELEGRAM_CHAT_ID = "telegram_admin_chat_id"

# 2026-09-19 新增：總公司排程伺服器（VM，與公司 Windows 主機同網段）。
# 各系統排程「主跑」主機的連線資料，部署／遠端維護時讀這裡，不要寫死在程式或 .bat。
KEY_SCHED_HOST = "sched_server_host"
KEY_SCHED_USER = "sched_server_user"
KEY_SCHED_PASSWORD = "sched_server_password"

# 2026-09-26 新增：聯成電腦 email 系統（OpenWebMail）網址，帳密同學管。
# 各系統登入信箱取信（CAAC 驗證碼、週會報告盤查…）一律經 lccnet_mail.py。
KEY_WEBMAIL_URL = "lcc_webmail_url"

# 2026-10-23 新增：系統通知寄件 Gmail（hq.lccnet.com.tw@gmail.com）與應用程式密碼，跨系統共用。
# 原本各系統放在 Zeabur 環境變數 EMAIL_SENDER/EMAIL_PASSWORD，10/14 Zeabur 外洩後改集中存這裡，
# 由 CAAC 主控台「全域設定 → 📧 系統寄信 Gmail」維護；各系統讀這組、環境變數只在全域 DB 連不上時備援。
KEY_SMTP_SENDER = "smtp_gmail_sender"
KEY_SMTP_APP_PASSWORD = "smtp_gmail_app_password"
# 寄件組別：不同系統用不同 Gmail 寄信。組別代碼接在 key 後面（"" 為預設組，"hr" → smtp_gmail_sender_hr）。
SMTP_PROFILES = [
    ("", "系統通知（hq，KPI 等）", "hq.lccnet.com.tw@gmail.com"),
    ("hr", "人才招募（hr，履歷系統）", "hr.lccnet.com.tw@gmail.com"),
]

# 2026-09-27 新增：Jev（OpenRouter Decisions API）共用金鑰。各系統 jev_client 讀取順序：
# 環境變數 OPENROUTER_API_KEY（系統專用）→ 這把共用金鑰 → 都沒有就停用 Jev。
# 明文存放（同學管密碼）；OpenRouter 端務必設每月額度上限。規劃見 D:/AI-SYS/tools/jev/。
KEY_OPENROUTER_SHARED_KEY = "openrouter_shared_key"

# 2026-09-27 新增：Anthropic（Claude）API 金鑰，跨系統共用。來源是 KPI 系統「AI 撰寫
# 主管審查回覆」用的那把；KPI 自 2026-09-27（V2.16）起改讀這把＋下方預設模型，
# Zeabur 的 ANTHROPIC_API_KEY 環境變數只在全域 DB 連不上時備援。其他系統建議同樣
# 以這把為主、自己的環境變數 ANTHROPIC_API_KEY 為備援 → 都沒有就停用 AI 功能。
KEY_ANTHROPIC_API_KEY = "anthropic_api_key"
# 用共用金鑰的系統預設呼叫哪個 Claude 模型（主控台下拉選單可改；各系統可用自己的設定覆蓋）。
KEY_ANTHROPIC_MODEL = "anthropic_default_model"
ANTHROPIC_MODELS = [
    ("claude-sonnet-5-6", "Claude Sonnet 5.6（預設：速度與品質平衡）"),
    ("claude-opus-5-6", "Claude Opus 5.6（品質較高、較貴）"),
    ("claude-fable-5-2", "Claude Fable 5.2（最強、最貴）"),
    ("claude-haiku-5-5", "Claude Haiku 5.5（最快、最便宜）"),
    ("claude-sonnet-5-5", "Claude Sonnet 5.5（前一版）"),
    ("claude-opus-5-5", "Claude Opus 5.5（前一版）"),
]
# ⚠️ Sonnet 5.6 關不掉思考：thinking 傳 disabled 或 between_tools 都會 400，要省就用
#    output_config.effort="low"。between_tools 只有 Sonnet 5.5 收，程式要先比對模型再送。
DEFAULT_ANTHROPIC_MODEL = "claude-sonnet-5-6"

# 2026-10-01 新增：排程衛兵（Sentinel，⑮ 排程維運 sentinel/sentinel.py）設定，
# 維護入口 CAAC 主控台「設定 → 🛡️ 排程衛兵」。值一律存字串，未設定時用 SENTINEL_DEFAULTS。
KEY_SENTINEL_ENABLED = "sentinel_enabled"
KEY_SENTINEL_PRIMARY_HOST = "sentinel_primary_host"
KEY_SENTINEL_WINDOW_START = "sentinel_window_start"
KEY_SENTINEL_WINDOW_END = "sentinel_window_end"
KEY_SENTINEL_INTERVAL_MIN = "sentinel_interval_min"
KEY_SENTINEL_KEYWORDS = "sentinel_keywords"
KEY_SENTINEL_EXCLUDE_KEYWORDS = "sentinel_exclude_keywords"
KEY_SENTINEL_MAX_FIX_ATTEMPTS = "sentinel_max_fix_attempts"
KEY_SENTINEL_AUTOFIX_ENABLED = "sentinel_autofix_enabled"
# LINE Messaging API（LINE Notify 已於 2025-03-31 停止服務）。空值時衛兵改發 Telegram。
KEY_LINE_CHANNEL_TOKEN = "line_channel_access_token"
KEY_LINE_ADMIN_USER_ID = "line_admin_user_id"
SENTINEL_HOSTS = ["windows", "vm"]
SENTINEL_DEFAULTS = {
    KEY_SENTINEL_ENABLED: "true",
    KEY_SENTINEL_PRIMARY_HOST: "windows",
    KEY_SENTINEL_WINDOW_START: "08:00",
    KEY_SENTINEL_WINDOW_END: "22:00",
    KEY_SENTINEL_INTERVAL_MIN: "30",
    KEY_SENTINEL_KEYWORDS: "\n".join(["【排程】", "排程未回報", "排程失敗", "停擺",
                                      "異常", "備援", "已過期", "Zeabur"]),
    KEY_SENTINEL_EXCLUDE_KEYWORDS: "\n".join(["排程已恢復", "已恢復", "簽到退", "切換完成", "Zeabur 完成"]),
    KEY_SENTINEL_MAX_FIX_ATTEMPTS: "2",
    KEY_SENTINEL_AUTOFIX_ENABLED: "true",
}

# 2026-11-02 新增：各系統 PG 資料庫帳密（lcc-kpi-pg 執行個體上的系統 DB），存獨立表
# db_credentials（不是 settings），只有 db_secrets_reader（sentinel_app）讀得到。給本機維運工具
# （經 cloud-sql-proxy）與 ⑮ 排程衛兵讀；各系統線上服務仍用自己部署環境的 PG_* 變數。
# (DB 名稱, 系統, 應用帳號)；應用帳號只是主控台帳號欄的預設值，實際以存進來的為準。
PG_DATABASES = [
    ("procure", "③ 總務採購", "procure_app"),
    ("kpi", "② KPI", "kpi_app"),
    ("resume", "① 人才招募（履歷）", "resume_app"),
    ("welfare", "⑨ 職福會", "welfare_app"),
    ("branch_dashboard", "⑫ 分公司管理看板（12/11 起在 lcc-app-host 自建 PG 35.194.240.137:15433，非 Cloud SQL）", "branch_app"),
    ("ttqs_eval", "⑭ TTQS 評鑑", "ttqs_app"),
    ("caac", "⑪ CAAC 名單分派", "caac_app"),
    ("academy", "⑱ AI 優化官網", "academy_app"),
    ("fuhua", "⑳ 富華財務系統", "fuhua_app"),
    ("lkk_sys", "㉒ CEO 管理看板", "lkk_app"),
    ("sulic", "㉖ SU 授權管理系統", "sulic_app"),
    ("finaudit", "㉕ 財務資料盤查系統", "finaudit_app"),
]

# 2026-11-21 新增：同樣存 db_credentials、但不是獨立系統 DB 的專用帳號（key 不是 DB 名）。
# 只在主控台全域設定顯示；不列入共同協作「可授權資料庫」。(key, 用途, 帳號)
PG_EXTRA_ACCOUNTS = [
    ("feed_mkt", "CEO 看板彙整（行銷寫入，lkk_sys 的 feed schema）", "feed_mkt_writer"),
    ("agency_feed", "代操公司報表（行銷排程主機唯讀，leo_sys 的 agency_feed schema）", "agency_feed_ro"),
]

DEFAULT_BASE_URL = "https://student.lccnet.com.tw"
DEFAULT_WEBMAIL_URL = "http://mail.lccnet.com.tw"


def _conn_kwargs():
    """連線參數。本機走 cloud-sql-proxy 的 TCP，雲端走 unix socket。

    帳密與主機一律純讀 os.environ，比照 db.py 的慣例（機密不進設定檔）。
    優先吃 LCCNET_CONFIG_PG_* ，讓呼叫端能用獨立的唯讀帳號連這個共用 DB，
    不必跟自己系統的主 DB 帳號綁在一起；沒設就退回該系統既有的 PG_* 設定。
    """
    def pick(name, default=None):
        return (os.environ.get("LCCNET_CONFIG_PG_" + name)
                or os.environ.get("PG_" + name) or default)

    user = pick("USER", "caac_app")
    password = pick("PASSWORD", "")
    host = pick("HOST")
    port = int(pick("PORT", "5432"))
    conn_name = (os.environ.get("LCCNET_CONFIG_PG_CONNECTION_NAME")
                 or os.environ.get("PG_CONNECTION_NAME") or CONNECTION_NAME)
    if host:
        return dict(host=host, port=port, dbname=DB_NAME, user=user,
                    password=password, connect_timeout=20)
    return dict(host="/cloudsql/%s" % conn_name, dbname=DB_NAME,
                user=user, password=password)


def connect():
    conn = psycopg2.connect(**_conn_kwargs())
    conn.autocommit = True
    return conn


CACHE_TTL = 300                 # 秒；改設定後其他程序最多這麼久才生效
_cache = {}                     # 表名 → (讀取時間, {第一欄: 其餘欄})
_cache_lock = threading.Lock()


def _read_table(sql, conn):
    """第一欄當 key；只有兩欄時值是第二欄，否則是其餘欄的 tuple。"""
    own = conn is None
    c = connect() if own else conn
    try:
        with c.cursor() as cur:
            cur.execute(sql)
            return {r[0]: (r[1] if len(r) == 2 else tuple(r[1:])) for r in cur.fetchall()}
    finally:
        if own:
            c.close()


def _cached(table, sql, conn=None):
    """整張表的快取。過期重讀失敗沿用舊值；從沒讀成功過就把例外往上拋。"""
    with _cache_lock:
        hit = _cache.get(table)
        if hit and time.monotonic() - hit[0] < CACHE_TTL:
            return hit[1]
        try:
            data = _read_table(sql, conn)
        except Exception as e:
            if not hit:
                raise
            reason = (str(e).strip().splitlines() or [type(e).__name__])[0]
            print("[lccnet_config] 重讀 %s 失敗，沿用舊快取：%s" % (table, reason),
                  file=sys.stderr)
            _cache[table] = (time.monotonic() - CACHE_TTL + 60, hit[1])   # 1 分鐘後再試
            return hit[1]
        _cache[table] = (time.monotonic(), data)
        return data


def _cache_put(table, key, value):
    with _cache_lock:
        if table in _cache:
            _cache[table][1][key] = value


def get(key, default=None, conn=None):
    """讀一個設定值（5 分鐘快取，見本檔開頭）。空字串當成沒設定，回 default。"""
    v = _cached("settings", "SELECT key, value FROM settings", conn).get(key)
    return v if v else default


def set(key, value, by="console", conn=None):
    """寫一個設定值。只有 CAAC 主控台（caac_app）有權限，其他系統會被 DB 擋下。"""
    own = conn is None
    c = connect() if own else conn
    try:
        with c.cursor() as cur:
            cur.execute("""INSERT INTO settings (key, value, updated_by, updated_at)
                           VALUES (%s, %s, %s, now())
                           ON CONFLICT (key) DO UPDATE
                           SET value=EXCLUDED.value, updated_by=EXCLUDED.updated_by,
                               updated_at=now()""", (key, str(value), by))
    finally:
        if own:
            c.close()
    _cache_put("settings", key, str(value))


def is_set(key, conn=None):
    """是否已設定。空字串當成沒設定——清除是寫入空字串，沒有刪除介面。"""
    return bool(get(key, conn=conn))


def get_credentials(conn=None):
    """回傳 (帳號, 密碼)。兩者缺一就丟 RuntimeError，不回半套讓呼叫端拿去登入失敗。"""
    acc = get(KEY_ACCOUNT, conn=conn)
    pwd = get(KEY_PASSWORD, conn=conn)
    if not acc or not pwd:
        raise RuntimeError(
            "全域設定尚未填入學管帳號／密碼。請到 CAAC 名單分派系統主控台的"
            "「設定 → 全域設定（內部）」分頁填寫。")
    return acc, pwd


def get_todo_token(conn=None):
    return get(KEY_TODO_TOKEN, conn=conn)


def get_base_url(conn=None):
    return get(KEY_BASE_URL, DEFAULT_BASE_URL, conn=conn)


def get_webmail_url(conn=None):
    """聯成電腦 email 系統網址，登入帳密＝學管帳密。用法見 lccnet_mail.py。"""
    return get(KEY_WEBMAIL_URL, DEFAULT_WEBMAIL_URL, conn=conn)


def smtp_keys(profile=""):
    """寄件組別對應的 (寄件信箱 key, 應用程式密碼 key)。"""
    sfx = "_" + profile if profile else ""
    return KEY_SMTP_SENDER + sfx, KEY_SMTP_APP_PASSWORD + sfx


def get_smtp(conn=None, profile=""):
    """系統寄信 Gmail：回傳 (寄件信箱, 應用程式密碼)，未設定的欄位為 None。
    profile 見 SMTP_PROFILES（"" 預設組 hq、"hr" 履歷系統）。"""
    ks, kp = smtp_keys(profile)
    return get(ks, conn=conn), get(kp, conn=conn)


def get_todo_api_url(conn=None):
    return get(KEY_TODO_API_URL, conn=conn)


def get_telegram_bot_token(conn=None):
    """跨系統排程失敗通知用的 Bot Token。

    ⚠️ 這**不是** CAAC 自己 `telegram_notify.py` 讀的那個——CAAC 的管理員
    警示（主機停擺／備援接手等）token 存在 CAAC 自己的 DB（Fernet 加密）。
    這裡是給其他系統（每日業績系統等）用的，明文存放在這個共用表——
    跟學管密碼一樣，防線是 DB 帳號權限，不是加密（見本檔開頭的設計決定）。
    可以填同一個 Bot 的 token，也可以另開一個，兩邊互不影響。
    維護入口同樣是 CAAC 主控台「設定 → 全域設定（外部）」，但是另一個獨立欄位。
    """
    return get(KEY_TELEGRAM_BOT_TOKEN, conn=conn)


def get_telegram_chat_id(conn=None):
    return get(KEY_TELEGRAM_CHAT_ID, conn=conn)


def get_openrouter_shared_key(conn=None):
    """Jev 共用金鑰；沒設回 None（呼叫端就停用 Jev）。"""
    return (get(KEY_OPENROUTER_SHARED_KEY, "", conn=conn) or "").strip() or None


def get_anthropic_api_key(conn=None):
    """Anthropic（Claude）共用金鑰；沒設回 None（呼叫端就停用 AI 功能）。"""
    return (get(KEY_ANTHROPIC_API_KEY, "", conn=conn) or "").strip() or None


def get_anthropic_model(conn=None):
    """共用金鑰的預設 Claude 模型 ID；沒設回 DEFAULT_ANTHROPIC_MODEL（claude-sonnet-5-6）。"""
    return (get(KEY_ANTHROPIC_MODEL, "", conn=conn) or "").strip() or DEFAULT_ANTHROPIC_MODEL


def get_pg_credentials(dbname, conn=None):
    """某系統 PG 資料庫的 (帳號, 密碼)，讀 db_credentials 表；未設定的欄位為 None。

    讀不到（沒有 db_secrets_reader 權限、連不上、沒有這列）一律回 (None, None)、
    不丟例外，原因寫一行到 stderr（不含密碼）。
    """
    try:
        r = _cached("db_credentials", "SELECT dbname, username, password FROM db_credentials",
                    conn).get(dbname)
    except psycopg2.Error as e:
        reason = (str(e).strip().splitlines() or [type(e).__name__])[0]
        print("[lccnet_config] get_pg_credentials(%s) 讀不到 db_credentials：%s"
              % (dbname, reason), file=sys.stderr)
        return None, None
    user = ((r[0] if r else "") or "").strip() or None
    pwd = (r[1] if r else "") or None
    if not user and not pwd:
        print("[lccnet_config] get_pg_credentials(%s)：db_credentials 尚未設定" % dbname,
              file=sys.stderr)
    return user, pwd


def set_pg_credentials(dbname, user, password, by="console", conn=None):
    """寫某系統 PG 資料庫帳密。password=None 表示密碼不變；清除＝帳號、密碼都傳 ""。
    只有 caac_app（db_credentials 擁有者）能寫，其他帳號會被 DB 擋下（丟 psycopg2 例外）。"""
    own = conn is None
    c = connect() if own else conn
    try:
        with c.cursor() as cur:
            cur.execute("""INSERT INTO db_credentials (dbname, username, password, updated_by, updated_at)
                           VALUES (%s, %s, %s, %s, now())
                           ON CONFLICT (dbname) DO UPDATE
                           SET username=EXCLUDED.username,
                               password=COALESCE(EXCLUDED.password, db_credentials.password),
                               updated_by=EXCLUDED.updated_by, updated_at=now()""",
                        (dbname, user, password, by))
    finally:
        if own:
            c.close()
    with _cache_lock:
        _cache.pop("db_credentials", None)     # 密碼可能是「不變」，下次整張重讀最準


def get_sentinel_settings(conn=None):
    """排程衛兵全部設定 {key: 字串}，未設定的 key 補 SENTINEL_DEFAULTS。"""
    keys = list(SENTINEL_DEFAULTS) + [KEY_LINE_CHANNEL_TOKEN, KEY_LINE_ADMIN_USER_ID]
    got = {k: v for k in keys for v in [get(k, conn=conn)] if v}
    out = dict(SENTINEL_DEFAULTS)
    out.update(got)
    return out


def get_sched_server(conn=None):
    """總公司排程伺服器 (host, user, password)；未設定的欄位為 None。

    明文存放，防線同學管密碼（DB 權限＋網路隔離）。維護入口：CAAC 主控台「設定 → 全域設定（內部）」。
    """
    return (get(KEY_SCHED_HOST, conn=conn), get(KEY_SCHED_USER, conn=conn),
            get(KEY_SCHED_PASSWORD, conn=conn))
