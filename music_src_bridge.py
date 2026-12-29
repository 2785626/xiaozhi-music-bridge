#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
music_src_bridge.py — 小智 (xiaozhi-plus-firmware) 自定义音乐源适配器
====================================================================

把两个已验证的免费华语音源包装成小智云端「音源API对接文档」要求的三接口契约：

    http://101.35.234.159/music_src_doc.html

    POST {base}/SearchMusicList              {"Keyword","Page"}  -> 歌曲列表
    GET  {base}/GetMusicDetail?id=           -> {"url","lyric","id"}
    POST {base}/SearchMusicRecommendedList   {"Keyword","Size"}  -> 歌曲列表

上游音源（均免费、无需部署）：
    * 酷我   https://api.hk0.cc/api/kuwo   搜索带专辑/时长，直链 320k，含歌词
    * 网易云 https://meting.liveling.top   搜索/直链/歌词，已配 VIP Cookie

歌曲 id 规则：酷我 = "k<rid>"，网易云 = "n<songid>"（GetMusicDetail 按前缀路由）。

用法：
    python3 music_src_bridge.py                 # 监听 0.0.0.0:9123
    python3 music_src_bridge.py --port 8080 --key 你的密钥

部署后在后台「设备编辑 → 高级设置 → 音乐源自定义配置」填入（单行 JSON）：

    {"ApiKey":"","SearchMusicListApiUrl":"http://你的IP:9123/SearchMusicList","GetMusicDetailApiUrl":"http://你的IP:9123/GetMusicDetail","SearchMusicRecommendedListApiUrl":"http://你的IP:9123/SearchMusicRecommendedList"}

零第三方依赖，仅需 Python 3.8+。
"""

import argparse
import json
import os
import sys
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from concurrent.futures import ThreadPoolExecutor
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

UA = "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/126.0 Safari/537.36"
KUWO_API = "https://api.hk0.cc/api/kuwo"
METING_API = "https://meting.liveling.top/api"
# 网易云「热歌榜」歌单 id，推荐接口无关键词时用它兜底
NETEASE_HOT_PLAYLIST = "3778678"
TIMEOUT = 20

# 清秋API (api.hk0.cc) 账号 key：带上提配额。Render 侧用环境变量 HK0_KEY 注入；
# 为空则不带（无 key QPS10 对单设备流量也够用）。
HK0_KEY = os.environ.get("HK0_KEY", "").strip()
_HK0_HDRS = {"apikey": HK0_KEY} if HK0_KEY else None
URL_HTTPS = os.environ.get("URL_HTTPS", "0").strip().lower() not in ("", "0", "false")
KUWO_BR = os.environ.get("KUWO_BR", "3").strip() or "3"  # 1=FLAC 2=320k 3=128k 4=192k-ogg 5=Hi-Res

# 缓存：云端对同一首歌会反复调 detail（真机实测 90 秒 3 次），每次Oregon回国内
# 上游要 2-7s，而设备侧流请求只有 5s headers 预算——缓存让重复调用变 <1ms。
# 酷我直链有效期以小时计，60min TTL 安全。
_DETAIL_CACHE = {}
_DETAIL_TTL = 3600
_REC_CACHE = {}
_REC_TTL = 600
_LOCK = threading.Lock()

API_KEY = ""  # 由 --key 注入；为空则不校验


# ---------------------------------------------------------------- HTTP 工具

class _NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None  # 302 不跟随，交给调用方读 Location（避免下载整首音频）


def http_get(url: str, extra_headers: dict = None):
    """GET，返回 (最终URL, bytes)。302 时返回 (Location, None)，不下载音频。"""
    hdrs = {"User-Agent": UA, "Accept": "*/*"}
    if extra_headers:
        hdrs.update(extra_headers)
    req = urllib.request.Request(url, headers=hdrs)
    opener = urllib.request.build_opener(_NoRedirect)
    try:
        resp = opener.open(req, timeout=TIMEOUT)
        return resp.geturl(), resp.read()
    except urllib.error.HTTPError as e:
        if e.code in (301, 302, 303, 307, 308):
            return e.headers.get("Location") or "", None
        body = e.read()[:300]
        raise RuntimeError(f"upstream HTTP {e.code}: {url} {body!r}")


def http_json(url: str, extra_headers: dict = None):
    _, body = http_get(url, extra_headers)
    return json.loads(body.decode("utf-8", "replace"))


def to_https(url: str) -> str:
    """酷我直链升级 https（环境变量 URL_HTTPS=1 打开）。

    默认关：真机对账（12-29 07:50 UTC）显示云端在 https 直链下
    GetMusicRequestIdV2 → 500、search_music → 空结果；15:26 那轮 http 直链
    时 request id 创建成功（只是流 headers 超时）。设备只从云端拉 opus 流、
    不直连酷我，URL 只给云端 fetch 用——http 是已验证能用的那个。
    """
    if URL_HTTPS and url.startswith("http://"):
        return "https://" + url[len("http://"):]
    return url


# ---------------------------------------------------------------- 酷我 (hk0)

def kuwo_search(keyword: str, page: int, limit: int):
    """page 为 1 起始的页码（契约），hk0 上游 0 起始。"""
    q = urllib.parse.urlencode({
        "type": "search", "keyword": keyword,
        "page": max(page - 1, 0), "limit": min(max(limit, 1), 20),
    })
    d = http_json(f"{KUWO_API}?{q}", _HK0_HDRS)
    if d.get("code") != 200:
        return []
    out = []
    for x in (d.get("data") or {}).get("list") or []:
        out.append({
            "name": x.get("name", ""),
            "album": x.get("album", ""),
            "duration": int(x.get("duration") or 0),
            "singer": x.get("artist", ""),
            "id": "k" + str(x.get("rid") or x.get("id")),
        })
    return out


def kuwo_detail(rid: str):
    # br=3 → 128k mp3 (~4.3MB)：设备听的是云端现场转码的 opus，源码率几乎不影响
    # 听感；320k=10.8MB 时云端 fetch+转码喂不动，真机三轮流全早断（4.8%/7.8%/31.8%）。
    # KUWO_BR=2 可翻回 320k。
    base = f"{KUWO_API}?rid={urllib.parse.quote(rid)}&br={KUWO_BR}"
    def _url():
        try:
            d = http_json(base, _HK0_HDRS)
            return ((d.get("data") or {}).get("url")) or ""
        except RuntimeError:
            return ""
    def _lyric():
        try:
            d = http_json(base + "&type=lyric", _HK0_HDRS)
            return ((d.get("data") or {}).get("lyric")) or ""
        except RuntimeError:
            return ""
    with ThreadPoolExecutor(max_workers=2) as ex:  # url 与歌词并行，砍掉一趟串行往返
        fu, fl = ex.submit(_url), ex.submit(_lyric)
        return to_https(fu.result()), fl.result()


# ---------------------------------------------------------------- 网易云 (meting)

def meting_search(keyword: str):
    q = urllib.parse.urlencode({"server": "netease", "type": "search", "id": keyword})
    try:
        arr = http_json(f"{METING_API}?{q}")
    except RuntimeError:
        return []
    if not isinstance(arr, list):
        return []
    out = []
    for x in arr:
        sid = ""
        u = x.get("url") or ""
        if "id=" in u:
            sid = u.split("id=", 1)[1].split("&", 1)[0]
        if not sid:
            continue
        out.append({
            "name": x.get("title", ""),
            "album": "",
            "duration": 0,
            "singer": x.get("author", ""),
            "id": "n" + sid,
        })
    return out


def meting_detail(song_id: str):
    q = urllib.parse.urlencode({"server": "netease", "type": "url", "id": song_id})
    q2 = urllib.parse.urlencode({"server": "netease", "type": "lrc", "id": song_id})
    def _url():
        try:
            url, _ = http_get(f"{METING_API}?{q}")  # 302 Location 即真实音频地址
            return url or ""
        except RuntimeError:
            return ""
    def _lyric():
        try:
            _, body = http_get(f"{METING_API}?{q2}")
            return body.decode("utf-8", "replace")
        except RuntimeError:
            return ""
    with ThreadPoolExecutor(max_workers=2) as ex:
        fu, fl = ex.submit(_url), ex.submit(_lyric)
        return to_https(fu.result()), fl.result()


def meting_playlist(playlist_id: str, limit: int):
    q = urllib.parse.urlencode({"server": "netease", "type": "playlist", "id": playlist_id})
    try:
        arr = http_json(f"{METING_API}?{q}")
    except RuntimeError:
        return []
    if not isinstance(arr, list):
        return []
    out = []
    for x in arr[:limit]:
        u = x.get("url") or ""
        sid = u.split("id=", 1)[1].split("&", 1)[0] if "id=" in u else ""
        if not sid:
            continue
        out.append({
            "name": x.get("title", ""),
            "album": "",
            "duration": 0,
            "singer": x.get("author", ""),
            "id": "n" + sid,
        })
    return out


# ---------------------------------------------------------------- 业务逻辑

def do_search(keyword: str, page: int, size: int):
    items = kuwo_search(keyword, page, size) if keyword else []
    if len(items) < 3 and keyword:  # 酷我没结果时补网易云
        seen = {i["name"] for i in items}
        for x in meting_search(keyword):
            if x["name"] not in seen:
                items.append(x)
    return items[:size] if size > 0 else items


def do_detail(song_id: str):
    """带缓存的入口：同 id 在 TTL 内直接命中。"""
    sid = song_id.strip()
    with _LOCK:
        hit = _DETAIL_CACHE.get(sid)
        if hit and time.time() - hit[0] < _DETAIL_TTL:
            return dict(hit[1])
    data = _do_detail_raw(sid)
    if data.get("url"):
        with _LOCK:
            _DETAIL_CACHE[sid] = (time.time(), data)
    return data


def prewarm(song_ids, n=5):
    """搜索返回后后台预解析前几首：云端选歌再调 detail 时已命中缓存。
    0.4s 间隔错开，尊重酷我上游 QPS10。"""
    def _one(sid):
        try:
            do_detail(sid)
        except Exception:
            pass
    for i, sid in enumerate(song_ids[:n]):
        if sid:
            threading.Timer(i * 0.4, _one, args=(sid,)).start()


def _do_detail_raw(song_id: str):
    sid = song_id.strip()
    if sid.startswith("k"):
        url, lyric = kuwo_detail(sid[1:])
        if not url:  # 酷我拿不到就按网易云 id 再试一次
            url, lyric = meting_detail(sid[1:])
        return {"url": url, "lyric": lyric, "id": sid}
    if sid.startswith("n"):
        url, lyric = meting_detail(sid[1:])
        return {"url": url, "lyric": lyric, "id": sid}
    # 无前缀：先酷我后网易云
    url, lyric = kuwo_detail(sid)
    if url:
        return {"url": url, "lyric": lyric, "id": sid}
    url, lyric = meting_detail(sid)
    return {"url": url, "lyric": lyric, "id": sid}


def do_recommended(keyword: str, size: int):
    if keyword:
        return do_search(keyword, 1, size or 20)
    ck = ("hot", size or 20)
    with _LOCK:
        hit = _REC_CACHE.get(ck)
        if hit and time.time() - hit[0] < _REC_TTL:
            return hit[1]
    items = meting_playlist(NETEASE_HOT_PLAYLIST, size or 20)
    if not items:  # 榜单兜底失败就搜「热门歌曲」
        items = do_search("热门歌曲", 1, size or 20)
    if items:
        with _LOCK:
            _REC_CACHE[ck] = (time.time(), items)
    return items


# ---------------------------------------------------------------- HTTP 服务

def envelope(code, data, message="success"):
    return {"code": code, "message": message, "data": data}


YINLIU_PAGE = """<!doctype html>
<html lang="zh-CN">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>音流接入 · 小智音乐桥</title>
<style>
:root{color-scheme:dark}
*{box-sizing:border-box;margin:0;padding:0}
body{font-family:-apple-system,"PingFang SC","Microsoft YaHei",sans-serif;background:#10141c;color:#e8ecf4;min-height:100vh;padding:28px 18px;max-width:560px;margin:0 auto}
h1{font-size:26px;margin-bottom:6px}
.sub{color:#8b94a7;font-size:14px;margin-bottom:22px}
.card{background:#1a2130;border:1px solid #2a3348;border-radius:14px;overflow:hidden;margin-bottom:20px}
.row{display:flex;align-items:center;gap:10px;padding:13px 16px;border-bottom:1px solid #232c40}
.row:last-child{border-bottom:none}
.k{color:#8b94a7;font-size:13px;width:76px;flex-shrink:0}
.v{font-size:14px;font-family:ui-monospace,Menlo,monospace;flex:1;word-break:break-all}
button{background:#2b3a5e;color:#cdd7ee;border:none;border-radius:8px;padding:6px 12px;font-size:12px;cursor:pointer;flex-shrink:0}
button:active{background:#3b4f7e}
button.ok{background:#1f7a4d;color:#fff}
.steps{background:#1a2130;border:1px solid #2a3348;border-radius:14px;padding:16px 16px 16px 34px;margin-bottom:16px}
.steps li{font-size:14px;line-height:1.9;color:#c6cede}
.steps b{color:#fff}
.note{color:#69738a;font-size:12.5px;line-height:1.7}
</style>
</head>
<body>
<h1>🎵 音流接入</h1>
<p class="sub">在音流 App 里添加下面这个资料库（一次性配置）</p>
<div class="card">
  <div class="row"><span class="k">类型</span><span class="v">Subsonic</span><button onclick="cp(this,'Subsonic')">复制</button></div>
  <div class="row"><span class="k">服务器地址</span><span class="v">https://xiaozhi-music-hub.onrender.com</span><button onclick="cp(this,'https://xiaozhi-music-hub.onrender.com')">复制</button></div>
  <div class="row"><span class="k">用户名</span><span class="v">admin</span><button onclick="cp(this,'admin')">复制</button></div>
  <div class="row"><span class="k">密码</span><span class="v">BezgWAAi3kj9N5fzjr2u</span><button onclick="cp(this,'BezgWAAi3kj9N5fzjr2u')">复制</button></div>
</div>
<ol class="steps">
  <li>打开<b>音流</b> → 「添加资料库」</li>
  <li>服务类型选 <b>Subsonic</b>（不要选 Navidrome）</li>
  <li>地址只填到域名，<b>不要</b>加 /rest/</li>
  <li>保存登录，去搜索页搜歌，点歌即播</li>
</ol>
<p class="note">· 首次进入时曲库采集需要几分钟，稍等再刷新<br>· 在线搜索最多约 25 秒属正常<br>· 曲库源：网易云 / QQ / 酷我 / 酷狗 / 咪咕 / B站，免费可播曲目<br>· 服务器 15 分钟无访问会休眠，第一次打开约 30-60 秒唤醒</p>
<script>
function cp(btn, text){
  (navigator.clipboard ? navigator.clipboard.writeText(text) : Promise.reject())
    .then(function(){btn.textContent='\2713 已复制';btn.classList.add('ok');setTimeout(function(){btn.textContent='复制';btn.classList.remove('ok')},1500)})
    .catch(function(){var t=document.createElement('textarea');t.value=text;document.body.appendChild(t);t.select();document.execCommand('copy');t.remove();btn.textContent='已复制';setTimeout(function(){btn.textContent='复制'},1500)});
}
</script>
</body>
</html>
"""


class Handler(BaseHTTPRequestHandler):
    server_version = "MusicSrcBridge/1.0"

    # -- 工具 --------------------------------------------------------------
    def _send(self, obj, code=200):
        body = json.dumps(obj, ensure_ascii=False).encode("utf-8")
        self.send_response(code)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Access-Control-Allow-Origin", "*")
        self.end_headers()
        self.wfile.write(body)

    def _send_html(self, html, code=200):
        body = html.encode("utf-8")
        self.send_response(code)
        self.send_header("Content-Type", "text/html; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def _check_key(self):
        if not API_KEY:
            return True
        got = self.headers.get("ApiKey") or self.headers.get("apikey") or ""
        return got == API_KEY

    def _json_body(self):
        try:
            n = int(self.headers.get("Content-Length") or 0)
            raw = self.rfile.read(n) if n else b"{}"
            return json.loads(raw.decode("utf-8", "replace"))
        except Exception:
            return {}

    def _route(self, path: str):
        seg = path.rstrip("/").rsplit("/", 1)[-1].lower()
        return seg

    # -- 路由 --------------------------------------------------------------
    def do_HEAD(self):
        # Render 探活用 HEAD（日志里打过 501），/health 回 200
        u = urllib.parse.urlparse(self.path)
        seg = self._route(u.path)
        if seg in ("", "health", "ping", "yinliu"):
            self.send_response(200)
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.send_header("Content-Length", "0")
            self.end_headers()
        else:
            self.send_response(404)
            self.send_header("Content-Length", "0")
            self.end_headers()

    def do_OPTIONS(self):
        self.send_response(204)
        self.send_header("Access-Control-Allow-Origin", "*")
        self.send_header("Access-Control-Allow-Methods", "GET, POST, OPTIONS")
        self.send_header("Access-Control-Allow-Headers", "Content-Type, ApiKey")
        self.send_header("Content-Length", "0")
        self.end_headers()

    def do_GET(self):
        self._t0 = time.monotonic()
        u = urllib.parse.urlparse(self.path)
        seg = self._route(u.path)
        if seg in ("", "health", "ping"):
            return self._send(envelope(200, {"service": "music-src-bridge", "ok": True}))
        if seg == "yinliu":
            return self._send_html(YINLIU_PAGE)
        if seg == "probe":
            # 调试路由：从 Render(Oregon) 侧探测任意 URL 的可达性
            qs = urllib.parse.parse_qs(u.query)
            target = (qs.get("u") or [""])[0]
            info = {"url": target[:240]}
            try:
                req = urllib.request.Request(target, headers={
                    "User-Agent": UA, "Referer": "https://www.kuwo.cn/",
                    "Range": "bytes=0-4095"})
                with urllib.request.urlopen(req, timeout=15) as resp:
                    data = resp.read(4096)
                    info["status"] = resp.status
                    info["ctype"] = resp.headers.get("Content-Type", "")
                    info["crange"] = resp.headers.get("Content-Range", "")
                    info["head_hex"] = data[:12].hex()
                    info["magic_ok"] = bool(
                        data.startswith((b"ID3", b"fLaC", b"OggS", b"RIFF", b"MAC "))
                        or data[4:8] == b"ftyp"
                        or any(data[i] == 255 and data[i + 1] & 224 == 224
                                for i in range(len(data) - 1)))
                    info["body"] = data[:160].decode("utf-8", "replace")
            except Exception as exc:
                info["error"] = repr(exc)[:300]
            return self._send_html(json.dumps(info, ensure_ascii=False))
        if seg != "getmusicdetail":
            return self._send(envelope(400, None, f"unknown endpoint: {u.path}"), 200)
        if not self._check_key():
            return self._send(envelope(400, None, "invalid ApiKey"))
        song_id = (parse_qs_id(u.query) or "").strip()
        if not song_id:
            return self._send(envelope(400, None, "缺少 id 参数"))
        try:
            data = do_detail(song_id)
        except Exception as e:
            return self._send(envelope(500, None, f"detail error: {e}"))
        if not data.get("url") and not data.get("lyric"):
            return self._send(envelope(400, None, f"no url for id={song_id}"))
        return self._send(envelope(200, data))

    def do_POST(self):
        self._t0 = time.monotonic()
        u = urllib.parse.urlparse(self.path)
        seg = self._route(u.path)
        # 容错：契约路径可能带前缀（如 /music/SearchMusicList），按结尾段识别
        if seg not in ("searchmusiclist", "searchmusicrecommendedlist"):
            if "recommended" in seg:
                seg = "searchmusicrecommendedlist"
            elif "searchmusiclist" in seg:
                seg = "searchmusiclist"
        body = self._json_body()
        keyword = str(body.get("Keyword") or body.get("keyword") or "").strip()
        if not self._check_key():
            return self._send(envelope(400, None, "invalid ApiKey"))
        try:
            if seg == "searchmusicrecommendedlist":
                size = int(body.get("Size") or 20)
                data = do_recommended(keyword, size)
                sys.stderr.write("[bridge]   rec kw=%r size=%s -> %d items\n" % (keyword, size, len(data)))
            else:
                page = int(body.get("Page") or 1)
                size = int(body.get("Size") or 20)
                if not keyword:
                    return self._send(envelope(400, None, "缺少 Keyword"))
                if keyword.startswith("$"):
                    # 云端模板变量没插值就漏下来了（真机实测 control="$singer"）：
                    # 直接搜 "$singer" 会得空列表 → 云端 500。兜底给热歌榜。
                    sys.stderr.write("[bridge]   !! template keyword %r -> hot list\n" % keyword)
                    data = do_recommended("", size)
                else:
                    data = do_search(keyword, page, size)
                    prewarm([x.get("id", "") for x in data])
                sys.stderr.write("[bridge]   search kw=%r page=%s -> %d items\n" % (keyword, page, len(data)))
        except Exception as e:
            return self._send(envelope(500, None, f"search error: {e}"))
        return self._send(envelope(200, data))

    def log_message(self, fmt, *args):
        ms = ""
        t0 = getattr(self, "_t0", None)
        if t0 is not None:
            ms = " %.0fms" % ((time.monotonic() - t0) * 1000)
        sys.stderr.write("[bridge] %s %s%s\n" % (self.address_string(), fmt % args, ms))


def parse_qs_id(query: str):
    qs = urllib.parse.parse_qs(query)
    v = qs.get("id") or qs.get("Id")
    return v[0] if v else ""


def main():
    global API_KEY
    ap = argparse.ArgumentParser(description="小智自定义音乐源适配器")
    ap.add_argument("--host", default="0.0.0.0")
    # Render/HF 等平台会注入 PORT 环境变量，优先使用
    ap.add_argument("--port", type=int, default=int(os.environ.get("PORT") or 9123))
    ap.add_argument("--key", default="", help="可选 ApiKey（云端请求头 ApiKey 需一致）")
    a = ap.parse_args()
    API_KEY = a.key
    srv = ThreadingHTTPServer((a.host, a.port), Handler)
    print(f"music-src-bridge listening on {a.host}:{a.port}  (ApiKey: {'on' if API_KEY else 'off'})")
    try:
        srv.serve_forever()
    except KeyboardInterrupt:
        pass


if __name__ == "__main__":
    main()
