#!/usr/bin/env python3
"""信息雷达 · DeployVera 免费容器版
零依赖（Python 标准库）。多信源并行抓取 -> 缓存 -> 多宫格 HTML + JSON API。
信源与过滤规则移植自 ~/workspace/info-radar/track.py（2026-12-30 版）。
密钥只走环境变量：TAVILY_KEYS(逗号分隔多把轮换) / TGMENG_KEY / AIHOT_ACTOR / ACCESS_TOKEN(可选)
"""
import os, re, json, gzip, time, random, string, datetime, threading
import urllib.request, urllib.parse, xml.etree.ElementTree as ET
from concurrent.futures import ThreadPoolExecutor
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

PORT = int(os.environ.get("PORT", "8000"))
ACCESS_TOKEN = os.environ.get("ACCESS_TOKEN", "").strip()
REFRESH_INTERVAL = int(os.environ.get("REFRESH_INTERVAL", "1800"))      # 全量刷新间隔秒，默认30分钟
TAVILY_INTERVAL = int(os.environ.get("TAVILY_INTERVAL", "43200"))       # Tavily 单独节流，默认12小时，省额度
UA = {"User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) Chrome/131 info-radar/2.0"}

BLOCK = re.compile(r"抽奖|试用|推广|返利|薅羊毛|拼团|助力|砍一刀|广告|软文", re.I)
GRADE = [("S", re.compile(r"免费|开源|限免|白嫖|API|模型|Agent", re.I)),
         ("A", re.compile(r"工具|教程|发布|更新", re.I))]

def grade(title):
    if BLOCK.search(title or ""):
        return None
    for g, pat in GRADE:
        if pat.search(title or ""):
            return g
    return "B"

def keep(title):
    return grade(title) is not None

def get(url, extra=None, timeout=25):
    req = urllib.request.Request(url, headers={**UA, **(extra or {})})
    with urllib.request.urlopen(req, timeout=timeout) as r:
        data = r.read()
        if r.headers.get("Content-Encoding") == "gzip":
            data = gzip.decompress(data)
        return data

def post_json(url, payload, extra=None, timeout=25):
    req = urllib.request.Request(url, data=json.dumps(payload).encode(),
                                 headers={**UA, "Content-Type": "application/json", **(extra or {})},
                                 method="POST")
    with urllib.request.urlopen(req, timeout=timeout) as r:
        data = r.read()
        if r.headers.get("Content-Encoding") == "gzip":
            data = gzip.decompress(data)
        return data

def item(title, url, meta=""):
    return {"title": (title or "").strip(), "url": url or "", "meta": meta, "grade": grade(title) or "B"}

# ---------- 标题相似（去重三层之跨源/内部，移植 track.py） ----------
def norm_title(s):
    return re.sub(r"[^0-9a-z\u4e00-\u9fff]+", "", (s or "").lower())

def title_tokens(s):
    s = (s or "").lower()
    toks = set(re.findall(r"[a-z][a-z0-9.+-]{1,}", s))
    for run in re.findall(r"[\u4e00-\u9fff]{2,}", s):
        toks.update(run[i:i+2] for i in range(len(run) - 1))
    return toks

def similar(a, b):
    na, nb = norm_title(a), norm_title(b)
    if not na or not nb:
        return False
    if na == nb or (len(na) >= 8 and na in nb) or (len(nb) >= 8 and nb in na):
        return True
    ta, tb = title_tokens(a), title_tokens(b)
    return bool(ta and tb) and len(ta & tb) / max(1, min(len(ta), len(tb))) >= 0.55

# ---------- 各信源 ----------
_pushed = {"aihot": {"at": 0, "items": []}}
def src_aihot():
    pushed = _pushed["aihot"]
    if pushed["items"] and time.time() - pushed["at"] < 10800:
        return pushed["items"]
    relay = os.environ.get("AIHOT_RELAY_URL", "").strip()
    if relay:
        try:
            t = get(relay, {"Accept-Encoding": "gzip"}).decode(errors="ignore")
            items = [item(m.group(1), m.group(2)) for m in
                     re.finditer(r"^\d+\. \[([^\]]+)\]\((https?://[^)]+)\)", t, re.M)]
            if items:
                return items[:10]
        except Exception:
            pass
    actor = os.environ.get("AIHOT_ACTOR", "").strip()
    uas = [f"aihot-skill/2.0.0 aihot-actor/{actor}" if actor else UA["User-Agent"], UA["User-Agent"]]
    last = None
    for attempt in range(3):
        try:
            t = get("https://aihot.news/api/v1/agent/latest",
                    {"Accept-Encoding": "gzip", "User-Agent": uas[attempt % len(uas)]}).decode(errors="ignore")
            break
        except Exception as e:
            last = e; time.sleep(2 + attempt * 3)
    else:
        raise last
    items = []
    for m in re.finditer(r"^\d+\. \[([^\]]+)\]\((https?://[^)]+)\)", t, re.M):
        items.append(item(m.group(1), m.group(2)))
    return items[:10]

def src_radar():
    root = ET.fromstring(get("https://radar.zichuanlan.top/rss.xml"))
    return [item(i.findtext("title"), i.findtext("link"), i.findtext("category") or "")
            for i in root.iter("item") if keep(i.findtext("title"))][:15]

def src_hotnav():
    url = os.environ.get("HOTNAV_DATA_URL", "").strip()
    if not url:
        raise RuntimeError("未配置 HOTNAV_DATA_URL")
    t = get(url).decode(errors="ignore")
    sites = json.loads(t[t.index("["):t.rindex("]") + 1])
    sites.sort(key=lambda s: s.get("heat", 0), reverse=True)
    return [item(s["name"], s["url"], f"heat={s.get('heat')} {(s.get('desc') or '')[:60]}") for s in sites[:10]]

_stars_cache = {"at": 0, "items": []}
def src_stars():
    user = os.environ.get("GITHUB_USER", "").strip()
    if not user:
        raise RuntimeError("未配置 GITHUB_USER")
    if _stars_cache["items"] and time.time() - _stars_cache["at"] < 21600:  # 6小时缓存,避GitHub未授权限流
        return _stars_cache["items"]
    headers = {"Accept": "application/vnd.github+json"}
    tok = os.environ.get("GITHUB_TOKEN", "").strip()
    if tok:
        headers["Authorization"] = f"Bearer {tok}"
    data = json.loads(get(f"https://api.github.com/users/{user}/starred?per_page=10&sort=created&direction=desc", headers))
    items = [item(r["full_name"], r["html_url"], (r.get("description") or "")[:70]) for r in data]
    _stars_cache.update(at=time.time(), items=items)
    return items

def src_itc():
    h = get("https://open.itc.cn/github/trend/repos?trendType=0",
            {"X-Requested-With": "XMLHttpRequest"}).decode(errors="ignore")
    repos = list(dict.fromkeys(re.findall(r'href="https://github\.com/([\w.-]+/[\w.-]+)"', h)))
    return [item(r, f"https://github.com/{r}") for r in repos[:15]]

def src_xiaohu():
    # 该 RSS 有 628KB 且服务端/代理常截断（urllib IncompleteRead），用部分内容正则抽前几条
    import http.client
    try:
        data = get("https://xiaohu.ai/rss.xml", timeout=30)
    except http.client.IncompleteRead as e:
        data = e.partial or b""
    text = data.decode(errors="ignore")
    items = []
    for m in re.finditer(r"<item>.*?<title>(?:<!\[CDATA\[)?(.*?)(?:\]\]>)?</title>.*?<link>(.*?)</link>",
                         text, re.S):
        items.append(item(re.sub(r"<[^>]+>", "", m.group(1)).strip(), m.group(2).strip()))
        if len(items) >= 8:
            break
    if not items:
        raise RuntimeError("小互 RSS 无可解析条目")
    return items

def src_hellogithub():
    root = ET.fromstring(get("https://hellogithub.com/rss", timeout=30))
    return [item(i.findtext("title"), i.findtext("link")) for i in list(root.iter("item"))[:5]]

def src_tgmeng():
    key = os.environ.get("TGMENG_KEY", "").strip()
    if not key:
        raise RuntimeError("未配置 TGMENG_KEY（云端直连另需住宅出口，原雷达经节点池）")
    d = json.loads(post_json("https://api-open.tgmeng.com/v1/hot/search",
                             {"mode": "REALTIME", "keywords": ["AI", "GitHub", "开源"],
                              "limit": 10, "distinct": True},
                             {"Authorization": f"Bearer {key}"}))
    return [item(i["title"], i.get("url", ""), i.get("source", "")) for i in d["data"]["items"]]

def src_xmon(other_titles):
    events, source = [], "MCP"
    try:
        raw = post_json("https://ai-xmon-0.352388732.workers.dev/mcp",
                        {"jsonrpc": "2.0", "id": 1, "method": "tools/call",
                         "params": {"name": "get_daily_report", "arguments": {}}},
                        {"Accept": "application/json, text/event-stream"}, timeout=30)
        d = json.loads(raw)
        text = "".join(c.get("text", "") for c in d["result"]["content"])
        rep = json.loads(text)
        for e in rep.get("events", []):
            events.append({"title": e.get("title", ""), "url": e.get("url", ""),
                           "importance": e.get("importance", 0), "category": e.get("category", "")})
        date = rep.get("date", "")
    except Exception:
        events = []
    if not events:
        source = "RSS兜底"
        root = ET.fromstring(get("https://siweimidu.github.io/ai-daily-xmon/feed.xml", timeout=30))
        raw_items = list(root.iter("item"))
        dates = [(i.findtext("guid") or "")[:10] for i in raw_items]
        date = max(dates) if dates else ""
        for i in raw_items:
            if (i.findtext("guid") or "").startswith(date):
                events.append({"title": i.findtext("title") or "", "url": i.findtext("link") or "",
                               "importance": 0, "category": ""})
    events.sort(key=lambda e: -e["importance"])
    kept, kept_titles, dup = [], [], 0
    for e in events:
        if not e["title"] or not keep(e["title"]):
            continue
        if any(similar(e["title"], t) for t in other_titles + kept_titles):
            dup += 1
            continue
        tag = f"重要度{e['importance']}·{e['category']}" if e["importance"] else "RSS"
        if e["category"] == "爆料":
            tag += " ⚠爆料未证实"
        kept.append(item(e["title"], e["url"], tag))
        kept_titles.append(e["title"])
        if len(kept) >= 12:
            break
    note = f"{date} 期 · {source} · 事件 {len(events)} · 重复剔除 {dup} · 爆料类须回原文核"
    return kept, note

def src_yupi(other_titles):
    from urllib.parse import quote
    items, stats = [], []
    # HackerNews
    try:
        n0, since = len(items), int(time.time()) - 2 * 86400
        for kw in ["AI agent", "computer use agent", "open source LLM", "AI video generation", "free API"]:
            d = json.loads(get("https://hn.algolia.com/api/v1/search_by_date?query=" + quote(kw) +
                               "&tags=story&hitsPerPage=5&numericFilters=" + quote(f"created_at_i>{since}")))
            for h in d.get("hits", []):
                if (h.get("points") or 0) < 5:
                    continue
                if not re.search(r"\b(AI|LLM|agent|agents|model|API|computer use|video generation|open.source)\b",
                                 h.get("title") or "", re.I):
                    continue
                items.append(("HN", h.get("title") or "",
                              h.get("url") or f"https://news.ycombinator.com/item?id={h.get('objectID')}",
                              f"{h.get('points')}分"))
        stats.append(f"HN {len(items)-n0}")
    except Exception:
        stats.append("HN 跳过")
    # B站
    try:
        n0 = len(items)
        buvid = "".join(random.choices(string.ascii_uppercase + string.digits, k=32))
        since = int(time.time()) - 3 * 86400
        for kw in ["AI智能体", "AI视频生成", "大模型发布", "免费API", "电脑操控Agent"]:
            d = json.loads(get("https://api.bilibili.com/x/web-interface/search/type?search_type=video&keyword=" +
                               quote(kw) + "&page=1&page_size=5&order=pubdate",
                               {"Referer": "https://search.bilibili.com/", "Cookie": f"buvid3={buvid}"}))
            for v in (d.get("data") or {}).get("result") or []:
                if (v.get("pubdate") or 0) < since:
                    continue
                title = re.sub(r"<[^>]+>", "", v.get("title") or "")
                items.append(("B站", title, f"https://www.bilibili.com/video/{v.get('bvid','')}",
                              v.get("author") or ""))
        stats.append(f"B站 {len(items)-n0}")
    except Exception:
        stats.append("B站 跳过")
    # 微博热搜
    try:
        n0 = len(items)
        d = json.loads(get("https://weibo.com/ajax/side/hotSearch", {"Referer": "https://weibo.com/"}))
        pat = re.compile(r"AI|人工智能|大模型|芯片|机器人|OpenAI|Gemini|ChatGPT|DeepSeek|英伟达|算力|自动驾驶|开源模型|智能体", re.I)
        for i, it in enumerate((d.get("data") or {}).get("realtime") or []):
            w = it.get("word") or ""
            if pat.search(w):
                items.append(("微博热搜", w, "https://s.weibo.com/weibo?q=" + quote("#" + w + "#"),
                              f"热搜第{i+1}"))
        stats.append(f"微博 {len(items)-n0}")
    except Exception:
        stats.append("微博 跳过")
    caps = {"HN": 6, "B站": 6, "微博热搜": 8}
    counts, kept, kept_titles, dup = {}, [], [], 0
    for src, title, url, meta in items:
        if not title or not keep(title) or counts.get(src, 0) >= caps[src]:
            continue
        if re.search(r"零基础入门到精通|全套实战教程|最全最细|保姆级教程", title):
            continue
        if any(similar(title, t) for t in other_titles + kept_titles):
            dup += 1
            continue
        kept.append(item(title, url, f"{src}·{meta}"))
        kept_titles.append(title)
        counts[src] = counts.get(src, 0) + 1
    return kept, f"关键词三源 {'/'.join(stats)} · 重复剔除 {dup} · B站/微博非官方接口失败静默跳过"

_tavily_cache = {"at": 0, "items": [], "note": "尚未抓取"}
_tavily_next = [0]

def src_tavily(other_titles):
    keys = [k.strip() for k in os.environ.get("TAVILY_KEYS", "").split(",") if k.strip()]
    if not keys:
        raise RuntimeError("未配置 TAVILY_KEYS")
    now = time.time()
    if _tavily_cache["items"] and now - _tavily_cache["at"] < TAVILY_INTERVAL:
        return _tavily_cache["items"], _tavily_cache["note"] + "（节流缓存）"
    queries = [("AI agent computer use model release", "news"),
               ("open source LLM new model release", "news"),
               ("AI video generation model release", "news"),
               ("AI模型发布 免费API额度", "general")]
    cand, used, fail = [], [], 0
    for query, topic in queries:
        got = None
        for _ in range(len(keys)):
            ki = _tavily_next[0] % len(keys)
            _tavily_next[0] += 1
            try:
                got = json.loads(post_json("https://api.tavily.com/search",
                                           {"query": query, "search_depth": "basic", "topic": topic,
                                            "time_range": "day", "max_results": 5, "include_answer": False},
                                           {"Authorization": f"Bearer {keys[ki]}"}))
                used.append(ki + 1)
                break
            except Exception:
                fail += 1
        if got:
            for res in got.get("results", []):
                cand.append((query, res.get("title") or "", res.get("url") or "",
                             res.get("published_date") or "", res.get("score") or 0))
    cand.sort(key=lambda x: -x[4])
    kept, kept_titles, dup, q_counts = [], [], 0, {}
    for query, title, url, pub, score in cand:
        if not title or not url or not keep(title) or len(kept) >= 10 or q_counts.get(query, 0) >= 3:
            continue
        if any(similar(title, t) for t in other_titles + kept_titles):
            dup += 1
            continue
        kept.append(item(title, url, query[:28] + ((" " + pub[:16]) if pub else "")))
        kept_titles.append(title)
        q_counts[query] = q_counts.get(query, 0) + 1
    note = f"4查询basic/近1天 · 候选 {len(cand)} · key轮换用第{used}把" + (f" · 失败切换{fail}次" if fail else "") + f" · 重复剔除 {dup}"
    _tavily_cache.update(at=now, items=kept, note=note)
    return kept, note

# ---------- 聚合 ----------
SOURCES = [
    ("aihot", "AIHOT 24h", "https://aihot.news", src_aihot),
    ("radar", "资源雷达", "https://radar.zichuanlan.top/?preset=verified", src_radar),
    ("hotnav", "ai-hot-nav 热榜", "https://github.com", src_hotnav),
    ("stars", "GitHub 最新 star", "https://github.com", src_stars),
    ("itc", "itc GitHub 日榜", "https://open.itc.cn/?tab=trends", src_itc),
    ("xiaohu", "小互 RSS", "https://xiaohu.ai/", src_xiaohu),
    ("hellogithub", "HelloGitHub 月刊", "https://hellogithub.com/", src_hellogithub),
    ("tgmeng", "tgmeng 热榜", "https://tgmeng.com/", src_tgmeng),
]
state = {"at": 0, "sections": [], "refreshing": False}
lock = threading.Lock()

def refresh():
    with lock:
        if state["refreshing"]:
            return
        state["refreshing"] = True
    try:
        sections = []
        def run(src):
            sid, name, home, fn = src
            try:
                return {"id": sid, "name": name, "home": home, "items": fn(), "note": "", "error": ""}
            except Exception as e:
                return {"id": sid, "name": name, "home": home, "items": [], "note": "",
                        "error": f"{type(e).__name__}: {e}"[:160]}
        with ThreadPoolExecutor(max_workers=8) as ex:
            sections = list(ex.map(run, SOURCES))
        other = [i["title"] for s in sections for i in s["items"]]
        for sid, name, home, fn in [
            ("xmon", "ai-daily-xmon X日报", "https://github.com/siweimidu/ai-daily-xmon", src_xmon),
            ("yupi", "yupi三源 HN/B站/微博", "https://github.com/liyupi/yupi-hot-monitor", src_yupi),
            ("tavily", "Tavily 通用搜索", "https://tavily.com", src_tavily),
        ]:
            try:
                items, note = fn(other)
                sections.append({"id": sid, "name": name, "home": home, "items": items, "note": note, "error": ""})
                other += [i["title"] for i in items]
            except Exception as e:
                sections.append({"id": sid, "name": name, "home": home, "items": [], "note": "",
                                 "error": f"{type(e).__name__}: {e}"[:160]})
        # stale-while-error: 某源本轮失败但上轮有数据时保留旧条目并标注，避免整段空白
        with lock:
            old = {s["id"]: s for s in state["sections"]}
        for s in sections:
            o = old.get(s["id"])
            if s["error"] and o and o["items"]:
                s["items"] = o["items"]
                s["note"] = (s["note"] + " " if s["note"] else "") + f"⚠本轮抓取失败({s['error'][:60]})，显示上轮数据"
                s["error"] = ""
        interest = re.compile(r"免费|开源|限免|额度|API|Agent|模型发布|computer use|Skydive|SkyCUA|网关|注册", re.I)
        with lock:
            prev_titles = {i["title"] for s in state["sections"] for i in s["items"]}
        for s in sections:
            for i in s["items"]:
                i["new"] = bool(prev_titles) and i["title"] not in prev_titles
                i["score"] = (3 if i["grade"] == "S" else 2 if i["grade"] == "A" else 1) + (2 if interest.search(i["title"]) else 0)
        with lock:
            state.update(at=time.time(), sections=sections)
    finally:
        with lock:
            state["refreshing"] = False

def refresher():
    while True:
        try:
            refresh()
        except Exception:
            pass
        time.sleep(REFRESH_INTERVAL)

# ---------- 页面 ----------
def esc(s):
    return (s or "").replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;").replace('"', "&quot;")

def render():
    at = state["at"]
    when = datetime.datetime.fromtimestamp(at).strftime("%Y-%m-%d %H:%M:%S") if at else "抓取中…"
    total = sum(len(s["items"]) for s in state["sections"])
    ok = sum(1 for s in state["sections"] if not s["error"])
    cards = []
    picks = sorted([dict(i, src=s["name"]) for s in state["sections"] for i in s["items"] if i.get("score", 0) >= 4],
                   key=lambda i: -i.get("score", 0))[:12]
    if picks:
        rows = "".join(
            f'<li data-g="{i["grade"]}"><span class="badge g{i["grade"]}">{i["grade"]}</span>'
            f'{"<span class=\"new\">NEW</span>" if i.get("new") else ""}'
            f'<a href="{esc(i["url"])}" target="_blank" rel="noopener">{esc(i["title"])}</a>'
            f'<span class="meta">{esc(i["src"])}</span></li>' for i in picks)
        cards.append(f'<section class="card pick"><h2>⭐ 精选速览<span class="count">{len(picks)}</span></h2><ul>{rows}</ul></section>')
    for s in state["sections"]:
        rows = []
        for i in s["items"]:
            meta = f'<span class="meta">{esc(i["meta"])}</span>' if i["meta"] else ""
            rows.append(f'<li data-g="{i["grade"]}"><span class="badge g{i["grade"]}">{i["grade"]}</span>'
                        f'{"<span class=\"new\">NEW</span>" if i.get("new") else ""}'
                        f'<a href="{esc(i["url"])}" target="_blank" rel="noopener">{esc(i["title"])}</a>{meta}</li>')
        body = "".join(rows) if rows else f'<p class="err">{esc(s["error"] or "暂无条目")}</p>'
        note = f'<p class="note">{esc(s["note"])}</p>' if s["note"] else ""
        cards.append(f'<section class="card"><h2><a href="{esc(s["home"])}" target="_blank" rel="noopener">{esc(s["name"])}</a>'
                     f'<span class="count">{len(s["items"])}</span></h2>{note}<ul>{body}</ul></section>')
    return f"""<!DOCTYPE html><html lang="zh-CN"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1"><title>信息雷达</title>
<style>
*{{box-sizing:border-box}}body{{margin:0;font-family:-apple-system,"PingFang SC","Microsoft YaHei",sans-serif;background:#0d1117;color:#e6edf3}}
header{{padding:20px 22px 8px;display:flex;flex-wrap:wrap;gap:12px;align-items:center}}
h1{{font-size:24px;margin:0}}.sub{{color:#8b949e;font-size:13px}}
input{{background:#161b22;border:1px solid #30363d;color:#e6edf3;border-radius:8px;padding:8px 12px;min-width:220px}}
button{{background:#1f6feb;border:0;color:#fff;border-radius:8px;padding:8px 14px;cursor:pointer}}
.grid{{display:grid;grid-template-columns:repeat(auto-fill,minmax(360px,1fr));gap:14px;padding:14px 22px 30px}}
.card{{background:#161b22;border:1px solid #30363d;border-radius:12px;padding:14px 16px}}
.card h2{{font-size:16px;margin:0 0 8px}}.card h2 a{{color:#58a6ff;text-decoration:none}}
.count{{float:right;color:#8b949e;font-size:13px}}ul{{list-style:none;margin:0;padding:0}}
li{{padding:6px 0;border-top:1px solid #21262d;font-size:14px;line-height:1.45}}
li a{{color:#e6edf3;text-decoration:none}}li a:hover{{color:#58a6ff}}
.badge{{display:inline-block;min-width:18px;text-align:center;border-radius:4px;font-size:11px;padding:1px 4px;margin-right:6px;font-weight:700}}
.gS{{background:#da3633;color:#fff}}.gA{{background:#d29922;color:#111}}.gB{{background:#30363d;color:#8b949e}}
.meta{{display:block;color:#8b949e;font-size:12px;margin-left:24px}}
.note,.err{{color:#8b949e;font-size:12px;margin:4px 0}}.err{{color:#f85149}}
footer{{padding:0 22px 24px;color:#8b949e;font-size:12px}}
@media(max-width:480px){{.grid{{grid-template-columns:1fr;padding:10px}}header{{padding:14px 12px 4px}}}}
</style></head><body>
<header><h1>📡 信息雷达</h1><span class="sub">更新 {when} · {ok}/{len(state["sections"])} 源正常 · 共 {total} 条 · 每 {REFRESH_INTERVAL//60} 分钟自动刷新</span>
<input id="q" placeholder="过滤关键词…" oninput="flt()"><button onclick="ref()">立即刷新</button></header>
<div class="grid">{''.join(cards)}</div>
<footer>S/A/B 为规则定级（免费/开源/API/模型/Agent 优先），爆料类未经证实须回原文核。</footer>
<script>
function flt(){{var q=document.getElementById('q').value.toLowerCase();
document.querySelectorAll('li').forEach(function(li){{li.style.display=li.textContent.toLowerCase().includes(q)?'':'none'}})}}
function ref(){{fetch('/refresh',{{method:'POST'}}).then(function(){{setTimeout(function(){{location.reload()}},15000)}});
alert('已触发刷新，约15秒后自动重载')}}
setTimeout(function(){{location.reload()}},1800000)
</script></body></html>"""

class Handler(BaseHTTPRequestHandler):
    def log_message(self, *a):
        pass

    def _auth_ok(self, qs):
        if not ACCESS_TOKEN:
            return True
        if qs.get("token", [""])[0] == ACCESS_TOKEN:
            return True
        return f"radar_token={ACCESS_TOKEN}" in (self.headers.get("Cookie") or "")

    def do_GET(self):
        u = urllib.parse.urlparse(self.path)
        qs = urllib.parse.parse_qs(u.query)
        if u.path == "/health":
            return self._send(200, "text/plain", "ok")
        if not self._auth_ok(qs):
            return self._send(401, "text/plain; charset=utf-8", "需要访问令牌：?token=…")
        if u.path == "/api.json":
            return self._send(200, "application/json; charset=utf-8",
                              json.dumps({"updated_at": state["at"], "sections": state["sections"]},
                                         ensure_ascii=False))
        if u.path in ("/", "/index.html"):
            headers = {}
            if ACCESS_TOKEN and qs.get("token", [""])[0] == ACCESS_TOKEN:
                headers["Set-Cookie"] = f"radar_token={ACCESS_TOKEN}; Path=/; Max-Age=2592000; HttpOnly; SameSite=Lax"
            return self._send(200, "text/html; charset=utf-8", render(), headers)
        return self._send(404, "text/plain", "not found")

    def do_POST(self):
        u = urllib.parse.urlparse(self.path)
        qs = urllib.parse.parse_qs(u.query)
        if u.path == "/ingest/aihot" and self._auth_ok(qs):
            try:
                length = int(self.headers.get("Content-Length") or 0)
                payload = json.loads(self.rfile.read(length) or b"{}")
                items = [item(i.get("title", ""), i.get("url", ""), i.get("meta", ""))
                         for i in payload.get("items", []) if i.get("title")][:15]
                if not items:
                    return self._send(400, "text/plain", "no items")
                _pushed["aihot"] = {"at": time.time(), "items": items}
                with lock:
                    for s in state["sections"]:
                        if s["id"] == "aihot":
                            s["items"] = items; s["error"] = ""
                            s["note"] = "经节点池推送 " + datetime.datetime.now().strftime("%H:%M")
                return self._send(200, "text/plain", f"ok {len(items)}")
            except Exception as e:
                return self._send(400, "text/plain", f"bad payload {type(e).__name__}")
        if u.path == "/refresh" and self._auth_ok(qs):
            if time.time() - state["at"] > 300:   # 5分钟冷却，防刷额度
                threading.Thread(target=refresh, daemon=True).start()
            return self._send(202, "text/plain", "refreshing")
        return self._send(404, "text/plain", "not found")

    def _send(self, code, ctype, body, headers=None):
        data = body.encode() if isinstance(body, str) else body
        headers = dict(headers or {})
        if len(data) > 2048 and "gzip" in (self.headers.get("Accept-Encoding") or ""):
            data = gzip.compress(data)
            headers["Content-Encoding"] = "gzip"
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(data)))
        for k, v in (headers or {}).items():
            self.send_header(k, v)
        self.end_headers()
        self.wfile.write(data)

if __name__ == "__main__":
    threading.Thread(target=refresher, daemon=True).start()
    print(f"info-radar listening on 0.0.0.0:{PORT}", flush=True)
    ThreadingHTTPServer(("0.0.0.0", PORT), Handler).serve_forever()
