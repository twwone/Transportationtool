"""清單（測試版）：Orion 擴充功能在 missav 打開影片時回報，管理者在 /v/watch 查看。

獨立模組、資料存在自己的檔案（$STATE_DIRECTORY/vwatch.json），不碰收藏庫的資料。
要整套移除：還原到 git tag before-vwatch，並刪掉 vwatch.json。
"""
import hmac
import io
import json
import os
import re
import secrets
import threading
import time
import urllib.parse
import zipfile

from flask import Response, jsonify, render_template, request

KEEP_SEC = 90 * 86400
MAX_LOG = 3000
SLUG_RE = r"^[a-z0-9]+(-[a-z0-9]+)*-\d+[a-z]?(-uncensored-leak|-chinese-subtitle|-english-subtitle)?$"
PREFIX_RE = r"^(dm\d+|[a-z]{2})$"      # 影片網址前面只會有 dm12 這種編號或語言代碼

_FILE = os.path.join(os.environ["STATE_DIRECTORY"], "vwatch.json") if os.environ.get("STATE_DIRECTORY") else ""
_lock = threading.Lock()
_db = {"users": {}, "log": [], "acts": [], "self": None, "tokens": {}}
if _FILE and os.path.exists(_FILE):
    with open(_FILE, encoding="utf-8") as _f:
        _db = json.load(_f)
_db.setdefault("self", None)
_db.setdefault("tokens", {})
_db.setdefault("acts", [])
_migrated = False
for _t, _u in _db["users"].items():          # 舊檔補進永久 token 清單
    if _t not in _db["tokens"]:
        _db["tokens"][_t] = {"name": _u["name"]}; _migrated = True


def _self_token() -> str:
    """本機（管理者本人）用的固定 token，建立一次後永遠有效、不出現在可刪清單。"""
    if not _db.get("self"):
        _db["self"] = {"token": "self-" + secrets.token_urlsafe(12), "name": "我", "ts": int(time.time())}
        _save_nolock()
    return _db["self"]["token"]

def _name_of(token: str):
    """token 對應的名字；不存在回 None。"""
    if _db.get("self") and token == _db["self"]["token"]:
        return _db["self"]["name"]
    t = _db["tokens"].get(token)
    return t["name"] if t else None

def _day(ts) -> int:
    """台灣時間的第幾天，用來判斷兩筆是不是同一天。"""
    return int(ts + 8 * 3600) // 86400

def _save_nolock():
    """清掉過期紀錄並存檔；呼叫前要先拿 _lock。"""
    cut = time.time() - KEEP_SEC
    _db["log"] = [r for r in _db["log"] if r["ts"] > cut][:MAX_LOG]
    _db["acts"] = [r for r in _db["acts"] if r["ts"] > cut][:MAX_LOG]
    if _FILE:
        tmp = _FILE + ".tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(_db, f, ensure_ascii=False)
        os.replace(tmp, _FILE)

_save = _save_nolock

if _migrated:          # 遷移過就立刻存檔，避免永久清單只存在記憶體
    _save_nolock()


_BROWSE = {"search": "搜尋", "genres": "分類", "genre": "分類", "actresses": "女優", "actress": "女優",
           "makers": "片商", "maker": "片商", "labels": "廠牌", "label": "廠牌",
           "series": "系列", "tags": "標籤", "tag": "標籤", "directors": "導演"}

# 廣告彈窗頁：不收也不顯示，之後看到新的加在這裡（比對去掉語言前綴後的第一段）
_ADS = {"pop", "popup", "popunder"}


def _act_label(path: str):
    """從路徑給一個 (類別, 關鍵字)。認不出的歸「其他」＋去掉語言前綴的原始路徑。
    首頁之類沒有內容的回 None。分類規則之後可隨時調整，會套用到已收集的舊資料。"""
    segs = [x for x in (path or "").split("/") if x]
    if segs and _is_video("/".join(segs)):   # 影片走影片那支，不記成瀏覽
        return None
    low = [x.lower() for x in segs]
    for i, s in enumerate(low):
        if s in _BROWSE and i + 1 < len(segs):
            term = urllib.parse.unquote(segs[i + 1]).strip()[:60]
            if term and not re.match(SLUG_RE, term.lower()):   # 後面接的其實是影片就不算
                return _BROWSE[s], term
    rest = [urllib.parse.unquote(seg) for seg, lo in zip(segs, low) if not re.match(PREFIX_RE, lo)]
    if not rest or rest[0].lower() in _ADS:
        return None
    return "其他", "/".join(rest).strip()[:60]

def _is_video(mpath: str) -> bool:
    segs = mpath.lower().split("/")
    return len(segs) <= 3 and bool(re.match(SLUG_RE, segs[-1])) and all(re.match(PREFIX_RE, s) for s in segs[:-1])


_CONTENT_JS = r"""(() => {
  const API = __API__, TOKEN = __TOKEN__;
  const SLUG = new RegExp(__SLUG__), PREFIX = new RegExp(__PREFIX__);
  let done = '', btn = null, busy = false;
  const isVideo = () => {
    const s = location.pathname.toLowerCase().split('/').filter(Boolean);
    return s.length > 0 && s.length <= 3 && SLUG.test(s[s.length - 1]) && s.slice(0, -1).every(x => PREFIX.test(x));
  };
  const toast = msg => {
    const d = document.createElement('div');
    d.textContent = msg;
    Object.assign(d.style, { position: 'fixed', left: '50%', bottom: '150px', transform: 'translateX(-50%)',
      background: 'rgba(30,30,40,.95)', color: '#fff', font: '500 14px -apple-system,sans-serif', whiteSpace: 'nowrap',
      padding: '10px 20px', borderRadius: '100px', zIndex: 2147483647, pointerEvents: 'none' });
    document.documentElement.appendChild(d);
    setTimeout(() => d.remove(), 2000);
  };
  const post = async (api, data) => {
    const body = JSON.stringify(data);
    try {
      return await (await fetch(api, { method: 'POST', body })).json();
    } catch (e) {   // 網站的安全規則擋住時，改由擴充功能背景送
      return await new Promise(ok => {
        try { chrome.runtime.sendMessage({ api, body }, r => ok(chrome.runtime.lastError ? null : r)); }
        catch (e2) { ok(null); }
      });
    }
  };
  const info = () => {
    const og = document.querySelector('meta[property="og:title"]');
    return { token: TOKEN, url: location.origin + location.pathname, title: (og && og.content) || document.title };
  };
  const fail = r => r && r.error === 'disabled' ? '功能已停用' : '沒有成功，請再試一次';

  // ── 收藏按鈕 ──
  const setBtn = saved => {
    btn.dataset.saved = saved ? '1' : '';
    btn.textContent = saved ? '✓ 已收藏' : '＋ 收藏';
    btn.style.background = saved ? 'rgba(40,40,52,.92)' : '#bf5af2';
  };
  const showBtn = saved => {
    if (!btn) {
      btn = document.createElement('button');
      btn.type = 'button';
      Object.assign(btn.style, { position: 'fixed', right: '14px', bottom: '96px', zIndex: 2147483647, color: '#fff',
        border: '1px solid rgba(255,255,255,.25)', borderRadius: '100px', padding: '0 18px', height: '44px', margin: 0,
        font: '700 15px -apple-system,sans-serif', boxShadow: '0 4px 16px rgba(0,0,0,.45)', cursor: 'pointer' });
      document.documentElement.appendChild(btn);
    }
    setBtn(saved);
  };
  const save = async () => {
    if (busy || btn.dataset.saved) return;
    busy = true; btn.textContent = '收藏中…';
    const r = await post(API + '/fav', info());
    busy = false;
    if (!btn) return;
    setBtn(!!(r && r.ok));
    toast(r && r.ok ? (r.dup ? '已經在收藏庫了' : '已加入收藏庫') : fail(r));
  };
  // 在最外層先攔下按鈕的點擊，網站的彈出廣告就不會跟著被觸發
  for (const t of ['pointerdown', 'pointerup', 'mousedown', 'mouseup', 'touchstart', 'touchend', 'click']) {
    window.addEventListener(t, e => {
      if (!btn || e.target !== btn) return;
      e.stopImmediatePropagation();
      if (t === 'click') { e.preventDefault(); save(); }
    }, { capture: true, passive: false });
  }

  // 搜尋／分類等瀏覽頁：出現這些關鍵路徑就記一筆（靜默，不跳提示）
  // 記所有非影片頁：去掉 dm12／語言 前綴後還有內容就算（分類交給後台，之後可調）
  const isBrowse = () => {
    const s = location.pathname.split('/').filter(Boolean);
    return s.some(x => !PREFIX.test(x.toLowerCase()));
  };
  let doneAct = '';
  const tick = async () => {
    const path = location.pathname;
    if (btn && path !== done) { btn.remove(); btn = null; }
    if (isVideo()) {
      if (path === done) return;
      if (!document.querySelector('meta[property="og:title"]') && !document.querySelector('video')) return;   // 還在載入或防機器人驗證頁
      done = path; doneAct = '';
      const r = await post(API, info());
      if (location.pathname !== path) return;
      toast(r && r.ok ? '已記錄' : fail(r));
      if (!r || r.error !== 'disabled') showBtn(!!(r && r.fav));
      return;
    }
    done = '';
    if (path === doneAct || !isBrowse()) return;
    doneAct = path;
    post(API + '/act', { token: TOKEN, url: location.origin + path });
  };
  tick();
  setInterval(tick, 1000);
})();
"""

_BG_JS = """chrome.runtime.onMessage.addListener((m, s, reply) => {
  fetch(m.api, { method: 'POST', body: m.body }).then(r => r.json()).then(reply, () => reply(null));
  return true;
});
"""


def _build_ext(token: str, base: str, domains: list, mv: int) -> bytes:
    sites = [f"*://{p}{d}/*" for d in domains for p in ("", "*.")]
    man = {
        "manifest_version": mv, "name": "清單", "version": "1.1",
        "description": "只在 missav 執行：打開影片時記錄番號、標題與時間，並可一鍵加入收藏庫",
        "icons": {"192": "icon.png"},
        "content_scripts": [{"matches": sites, "js": ["content.js"], "run_at": "document_start"}],
    }
    if mv == 3:
        man["background"] = {"service_worker": "bg.js"}
        man["host_permissions"] = [base + "/*"]
    else:
        man["background"] = {"scripts": ["bg.js"]}
        man["permissions"] = [base + "/*"]
        man["browser_specific_settings"] = {"gecko": {"id": "vwatch@transport.local"}}
    # Chrome 規則的 match pattern 不接受連接埠
    key = "host_permissions" if mv == 3 else "permissions"
    man[key] = [re.sub(r":\d+/\*$", "/*", man[key][0])]
    js = _CONTENT_JS
    for k, v in (("__API__", base + "/api/v/watch"), ("__TOKEN__", token), ("__SLUG__", SLUG_RE), ("__PREFIX__", PREFIX_RE)):
        js = js.replace(k, json.dumps(v))
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as z:
        z.writestr("manifest.json", json.dumps(man, ensure_ascii=False, indent=2))
        z.writestr("content.js", js)
        z.writestr("bg.js", _BG_JS)
        z.write(os.path.join(os.path.dirname(os.path.abspath(__file__)), "static", "icon-192.png"), "icon.png")
    return buf.getvalue()


def register(app, auth, parse, clean_title, get_domain, fav_add, fav_has):
    def base():
        return (os.environ.get("PUBLIC_BASE_URL") or request.host_url).rstrip("/")

    def admin():
        data = request.get_json(force=True, silent=True) or {}
        return data, auth(data) or owner_only(data)

    fails = {}

    def owner_only(data):
        """除了收藏庫密碼，還要是指定的設定檔（主機環境變數 VWATCH_OWNER）；沒設定就誰都看不到。"""
        ip = request.headers.get("X-Forwarded-For", "").split(",")[0].strip() or request.remote_addr or "?"
        now = time.time()
        recent = [t for t in fails.get(ip, []) if now - t < 900]
        if len(recent) >= 20:
            return jsonify({"error": "locked", "message": "嘗試太多次，15 分鐘後再試"}), 429
        owner = os.environ.get("VWATCH_OWNER", "")
        if owner and hmac.compare_digest(str(data.get("code", "")).encode(), owner.encode()):
            return None
        fails[ip] = recent + [now]
        return jsonify({"error": "not_owner", "message": "這個設定檔沒有權限"}), 403

    def dump():
        users = [{"token": t, "name": u["name"], "link": f"{base()}/v/join/{t}"} for t, u in _db["users"].items()]
        names = {t: v["name"] for t, v in _db["tokens"].items()}
        if _db.get("self"):
            names[_db["self"]["token"]] = _db["self"]["name"]
        log = [{**{k: v for k, v in r.items() if k != "t"}, "name": names.get(r["t"], "（已移除）")} for r in _db["log"]]
        def _act_row(r):
            path = r.get("path") or urllib.parse.urlparse(r.get("url", "")).path
            label = _act_label(path)
            if not label:      # 廣告等不算紀錄的，舊資料也一併不顯示
                return None
            kind, term = label
            return {"id": r["id"], "name": names.get(r["t"], "（已移除）"), "kind": kind, "term": term,
                    "url": f"https://{get_domain()}{path}", "ts": r["ts"]}
        acts = [a for a in map(_act_row, _db["acts"]) if a]
        st = _self_token()
        return jsonify({"ok": True, "users": users, "log": log, "acts": acts,
                        "selfZip": f"{base()}/api/v/watch/ext/{st}.zip",
                        "selfXpi": f"{base()}/api/v/watch/ext/{st}.xpi"})

    @app.route("/v/watch")
    def vwatch_page():
        return render_template("v_watch.html", join=None)

    @app.route("/v/join/<token>")
    def vwatch_join(token):
        u = _db["users"].get(token)
        if not u:
            return "這條連結已失效，請跟給你連結的人要新的。", 404
        return render_template("v_watch.html", join={"name": u["name"], "token": token, "site": f"https://{get_domain()}"})

    @app.route("/api/v/watch/ext/<token>.<kind>")
    def vwatch_ext(token, kind):
        valid = token in _db["tokens"] or (_db.get("self") and token == _db["self"]["token"])
        if not valid or kind not in ("zip", "xpi"):
            return "連結已失效", 404
        doms = list(dict.fromkeys(["missav.ws", get_domain()]))
        body = _build_ext(token, base(), doms, 3 if kind == "zip" else 2)
        return Response(body, mimetype="application/zip" if kind == "zip" else "application/octet-stream",
                        headers={"Content-Disposition": f'attachment; filename="watch-log.{kind}"', "Cache-Control": "no-store"})

    def out(obj, code=200):
        r = jsonify(obj)
        r.status_code = code
        r.headers["Access-Control-Allow-Origin"] = "*"
        return r

    def ext_request():
        """驗證擴充功能送來的資料，回 (資料, 影片, 錯誤)。用純文字送 JSON，瀏覽器就不會先送 CORS 預檢。"""
        if (request.content_length or 0) > 8192:
            return None, None, out({"error": "too_large"}, 413)
        data = request.get_json(force=True, silent=True)
        if not isinstance(data, dict):
            return None, None, out({"error": "bad_request"}, 400)
        if _name_of(str(data.get("token", ""))) is None:
            return None, None, out({"error": "disabled"}, 403)
        m = parse(str(data.get("url", ""))[:500])
        if not m or not _is_video(m["mpath"]):
            return None, None, out({"error": "not_video"}, 400)
        return data, m, None

    def video_url(m):
        return f"https://{get_domain()}/{m['mpath']}"

    @app.route("/api/v/watch/fav", methods=["POST"])
    def vwatch_fav():
        """影片頁的「＋收藏」：憑專屬連結的 token 加入收藏庫，只能加、不能看也不能刪。"""
        data, m, err = ext_request()
        if err:
            return err
        try:
            _, dup = fav_add(video_url(m), str(data.get("title", ""))[:300], "", _name_of(data["token"]) or "")
        except Exception as e:
            app.logger.warning(f"vwatch_fav: {type(e).__name__}")
            return out({"error": "store_unavailable"}, 503)
        return out({"ok": True, "dup": dup})

    @app.route("/api/v/watch", methods=["POST"])
    def vwatch_add():
        data, m, err = ext_request()
        if err:
            return err
        token = data["token"]
        with _lock:
            # 跟這個人最後一筆同一部：多半是重開瀏覽器時分頁自動載入，不新增也不改時間
            last = next((r for r in _db["log"] if r["t"] == token), None)
            if not last or last["slug"] != m["slug"]:
                now = int(time.time())
                # 同一天重看只留最新一筆；以前日子的紀錄保留在原本那天
                _db["log"] = [r for r in _db["log"] if not (
                    r["t"] == token and r["slug"] == m["slug"] and _day(r["ts"]) == _day(now))]
                _db["log"].insert(0, {
                    "id": secrets.token_hex(6), "t": token, "slug": m["slug"], "code": m["code"],
                    "title": clean_title(str(data.get("title", ""))[:300], m["code"]),
                    "url": video_url(m), "img": m["img"], "ts": now,
                })
                _save()
        return out({"ok": True, "fav": fav_has(video_url(m))})

    @app.route("/api/v/watch/act", methods=["POST"])
    def vwatch_act():
        """記錄搜尋／分類等瀏覽頁（不是影片）。"""
        if (request.content_length or 0) > 8192:
            return out({"error": "too_large"}, 413)
        data = request.get_json(force=True, silent=True)
        if not isinstance(data, dict):
            return out({"error": "bad_request"}, 400)
        token = str(data.get("token", ""))
        if _name_of(token) is None:
            return out({"error": "disabled"}, 403)
        path = urllib.parse.urlparse(str(data.get("url", ""))[:500]).path
        if not _act_label(path):
            return out({"ok": True, "skip": True})
        with _lock:
            _db["acts"] = [r for r in _db["acts"] if not (r["t"] == token and r.get("path") == path)]
            _db["acts"].insert(0, {"id": secrets.token_hex(6), "t": token, "path": path, "ts": int(time.time())})
            _save()
        return out({"ok": True})

    @app.route("/api/v/watch/admin", methods=["POST"])
    def vwatch_admin():
        data, err = admin()
        if err:
            return err
        act = data.get("act")
        if act == "check":
            return jsonify({"ok": True})
        with _lock:
            if act == "adduser":
                name = str(data.get("name", "")).strip()[:20]
                if not name:
                    return jsonify({"error": "missing_name"}), 400
                tok = secrets.token_urlsafe(12)
                _db["users"][tok] = {"name": name, "ts": int(time.time())}
                _db["tokens"][tok] = {"name": name}
            elif act == "clearuser":   # 只清掉這個人的紀錄，留在清單
                _db["log"] = [r for r in _db["log"] if r["t"] != data.get("token")]
                _db["acts"] = [r for r in _db["acts"] if r["t"] != data.get("token")]
            elif act == "deluser":     # 從清單移除＋清紀錄；token 留在永久清單，已裝的擴充功能照樣能用
                _db["users"].pop(data.get("token"), None)
                _db["log"] = [r for r in _db["log"] if r["t"] != data.get("token")]
                _db["acts"] = [r for r in _db["acts"] if r["t"] != data.get("token")]
            elif act == "del":
                _db["log"] = [r for r in _db["log"] if r["id"] != data.get("id")]
            elif act == "dela":
                _db["acts"] = [r for r in _db["acts"] if r["id"] != data.get("id")]
            elif act == "clear":
                _db["log"] = []
                _db["acts"] = []
            if act:
                _save()
            return dump()
