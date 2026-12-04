# -*- coding: utf-8 -*-
"""유튜브 키워드 검색 도구 (뷰트랩 대체용, 내 PC 전용)

실행: 실행.bat 더블클릭 → 브라우저에 http://127.0.0.1:8765 가 열린다.
API 키: 같은 폴더의 api_key.txt 에 키 한 줄만 넣는다.
외부 라이브러리 없이 파이썬 기본 기능만 쓴다.
"""
import json
import os
import random
import re
import sys
import time
import hashlib
import threading
from concurrent.futures import ThreadPoolExecutor
import urllib.parse
import urllib.request
import urllib.error
from datetime import datetime, timedelta, timezone
from http.server import ThreadingHTTPServer, BaseHTTPRequestHandler

BASE = os.path.dirname(os.path.abspath(__file__))
CACHE_DIR = os.path.join(BASE, "cache")
KEY_FILE = os.path.join(BASE, "api_key.txt")
QUOTA_FILE = os.path.join(BASE, "cache", "quota.json")
PORT = int(os.environ.get("PORT", "8765"))
API = "https://www.googleapis.com/youtube/v3/"
CACHE_HOURS = 12
MOCK = os.environ.get("MOCK") == "1"

# API 사용량(유닛) — 무료 한도는 하루 10,000
COST = {"search": 100, "videos": 1, "channels": 1, "playlistItems": 1}
CHANNEL_CACHE = os.path.join(CACHE_DIR, "channels.json")
CHANNEL_CACHE_DAYS = 1
PERF_EXP = 0.85          # 성과도 등급: 구독자 수를 0.85제곱으로 할인 (뷰트랩 197개 대조로 추정)
SHORTS_SEC = 180          # 이보다 길면 쇼츠가 아니다
SHORTS_CACHE = os.path.join(CACHE_DIR, "shorts.json")

os.makedirs(CACHE_DIR, exist_ok=True)
_lock = threading.Lock()


class ApiError(Exception):
    pass


def load_key():
    if not os.path.exists(KEY_FILE):
        return ""
    with open(KEY_FILE, encoding="utf-8-sig") as f:
        return f.read().strip()


# ---------- 사용량 기록 (태평양 시간 자정 기준으로 초기화되지만 근사치로 날짜별 기록) ----------
def _pt_today():
    return (datetime.now(timezone.utc) - timedelta(hours=8)).strftime("%Y-%m-%d")


def add_quota(units):
    with _lock:
        data = read_quota()
        data["used"] += units
        with open(QUOTA_FILE, "w", encoding="utf-8") as f:
            json.dump(data, f)


def read_quota():
    today = _pt_today()
    try:
        with open(QUOTA_FILE, encoding="utf-8") as f:
            data = json.load(f)
        if data.get("date") == today:
            return data
    except Exception:
        pass
    return {"date": today, "used": 0}


# ---------- 유튜브 API 호출 ----------
def call(endpoint, params):
    key = load_key()
    if not key:
        raise ApiError("api_key.txt 에 API 키가 없습니다. 사용법.md 를 보고 키를 넣어 주세요.")
    q = dict(params)
    q["key"] = key
    url = API + endpoint + "?" + urllib.parse.urlencode(q)
    try:
        with urllib.request.urlopen(url, timeout=20) as r:
            body = json.loads(r.read().decode("utf-8"))
    except urllib.error.HTTPError as e:
        try:
            err = json.loads(e.read().decode("utf-8"))["error"]
            reason = (err.get("errors") or [{}])[0].get("reason", "")
            msg = err.get("message", "")
        except Exception:
            reason, msg = "", str(e)
        if reason == "quotaExceeded":
            raise ApiError("오늘 API 사용 한도를 다 썼습니다. 한국시간 오후 4~5시쯤 초기화됩니다.")
        if reason in ("keyInvalid", "badRequest") and "key" in msg.lower():
            raise ApiError("API 키가 올바르지 않습니다. api_key.txt 를 확인해 주세요.")
        raise ApiError(f"유튜브 API 오류: {msg or reason}")
    except urllib.error.URLError as e:
        raise ApiError(f"인터넷 연결 오류: {e.reason}")
    add_quota(COST.get(endpoint, 1))
    return body


def cached(name, params, fn):
    raw = name + json.dumps(params, sort_keys=True, ensure_ascii=False)
    path = os.path.join(CACHE_DIR, hashlib.md5(raw.encode("utf-8")).hexdigest() + ".json")
    if os.path.exists(path) and time.time() - os.path.getmtime(path) < CACHE_HOURS * 3600:
        with open(path, encoding="utf-8") as f:
            data = json.load(f)
        data["cached"] = True
        return data
    data = fn()
    with open(path, "w", encoding="utf-8") as f:
        json.dump(data, f, ensure_ascii=False)
    data["cached"] = False
    return data


def parse_duration(iso):
    m = re.match(r"P(?:(\d+)D)?T?(?:(\d+)H)?(?:(\d+)M)?(?:(\d+)S)?", iso or "")
    if not m:
        return 0
    d, h, mi, s = (int(x or 0) for x in m.groups())
    return d * 86400 + h * 3600 + mi * 60 + s


PERIOD_DAYS = {"7": 7, "30": 30, "90": 90, "180": 180, "365": 365, "all": None}


STOPWORDS = set("""이렇게 이것 이거 안하면 하면 안 법 방법 받는 받는법 최대로 최대 진짜 꼭 무조건 모르면 손해 지금 당장 절대 왜 더 많이
가장 하세요 하는 알려드림 알려드립니다 총정리 정리 추천 vs VS 꿀팁 팁 이유 몰랐던 아직도 모르는 사람 분들 필수""".split())
PARTICLES = ("에서는", "하면", "하는", "하기", "으로", "에서", "예요", "이에요", "해요", "니다", "로", "를", "을", "은", "는", "의", "에", "도", "만", "요")


def core_terms(q):
    """검색 문장에서 핵심어만 뽑는다 (조사·꾸밈말 제거). 예: '예적금 이렇게 안하면 손해예요 이자 최대로 받는 법' → 예적금, 이자"""
    out = []
    for w in re.split(r"[\s,.!?·|/()\[\]\"'“”‘’~]+", q):
        if not w:
            continue
        for p in PARTICLES:
            if len(w) > len(p) + 1 and w.endswith(p):
                w = w[: -len(p)]
                break
        if w in STOPWORDS or len(w) < 2:
            continue
        out.append(w)
    return list(dict.fromkeys(out))


def api_search(q, order, period, length, pages=1):
    params = {
        "part": "snippet", "type": "video", "q": q, "maxResults": 50,
        "regionCode": "KR", "relevanceLanguage": "ko", "order": order,
    }
    days = PERIOD_DAYS.get(period)
    if days:
        after = datetime.now(timezone.utc) - timedelta(days=days)
        params["publishedAfter"] = after.strftime("%Y-%m-%dT%H:%M:%SZ")
    if length in ("short", "medium", "long"):
        params["videoDuration"] = length
    ids, token = [], None
    for _ in range(max(1, min(pages, 4))):
        p = dict(params)
        if token:
            p["pageToken"] = token
        res = call("search", p)
        ids += [it["id"]["videoId"] for it in res.get("items", []) if it.get("id", {}).get("videoId")]
        token = res.get("nextPageToken")
        if not token:
            break
    return ids


HANGUL = re.compile("[가-힣]")

def korean_only(vids):
    """한국 영상만: 제목이나 채널명에 한글이 있는 영상. regionCode=KR·relevanceLanguage=ko는 순위만 바꿀 뿐
    일본·미국 영상도 섞여 나와서(S&P500 검색에서 확인) 결과를 직접 거른다."""
    return [v for v in vids if HANGUL.search(v.get("title", "")) or HANGUL.search(v.get("channel", ""))]

def search_videos(q, period="90", order="relevance", pages=1, length="any", wide=False):
    """키워드 검색 → 조회수·구독자 붙여서 반환.
    wide: 유튜브 API는 한 번 검색에 결과가 적고 큰 채널 위주라(뷰트랩 대조로 확인),
          핵심어로 관련도·최신·조회수순을 더 검색하고, 내 영상 창고에서 제목이 맞는 영상도 더한다."""
    if MOCK:
        return mock_search(q, pages)
    ids = api_search(q, order, period, length, pages)
    core = core_terms(q)
    extra_q = " ".join(core[:2]) if core else q
    if wide:
        # 뷰트랩 대조 실험(2026-12-03): 작은 채널의 Good 영상은 관련도순·관련도순 쇼츠에서 잘 잡히고,
        # 최신순은 거의 못 잡았다. 조회수순은 큰 채널 Good 영상을 보탠다.
        plans = [(extra_q, "relevance", length), (extra_q, "viewCount", length)]
        if length in ("any", "short"):
            plans.append((extra_q, "relevance", "short"))
        if len(core) >= 2:
            plans.append((core[0], "relevance", length))
        for qq, o, ln in plans:
            if qq == q and o == order and ln == length:
                continue
            ids += api_search(qq, o, period, ln, 1)
        ids += library_match(core[:2] or [q], period, limit=150)
    ids = list(dict.fromkeys(ids))
    vids = enrich(ids)
    library_add(vids)
    return {"videos": vids, "core": extra_q if wide else None}


# ---------- 핫 비디오: 그날그날 급상승 영상 ----------
def hot_trend(cat="0"):
    """유튜브 공식 한국 인기 급상승 목록 (사용량 50개당 1)"""
    ids, token = [], None
    for _ in range(4):
        p = {"part": "id", "chart": "mostPopular", "regionCode": "KR", "maxResults": 50}
        if cat and cat != "0":
            p["videoCategoryId"] = cat
        if token:
            p["pageToken"] = token
        try:
            res = call("videos", p)
        except ApiError as e:
            if not ids and "API 오류" in str(e):
                raise ApiError("이 카테고리는 한국 인기 급상승 목록이 없습니다. 다른 카테고리를 골라 주세요.")
            raise
        ids += [it["id"] for it in res.get("items", [])]
        token = res.get("nextPageToken")
        if not token:
            break
    vids = enrich(ids)
    library_add(vids)
    return {"videos": vids}


def hot_field(keywords, days=2):
    """내 분야 키워드로 최근 N일 안에 올라온 영상을 조회수순으로 모은다 (키워드 1개당 사용량 약 100)"""
    after = (datetime.now(timezone.utc) - timedelta(days=days)).strftime("%Y-%m-%dT%H:%M:%SZ")
    ids = []
    for kw in keywords:
        p = {"part": "snippet", "type": "video", "q": kw, "maxResults": 50, "order": "viewCount",
             "regionCode": "KR", "relevanceLanguage": "ko", "publishedAfter": after}
        res = call("search", p)
        ids += [it["id"]["videoId"] for it in res.get("items", []) if it.get("id", {}).get("videoId")]
    ids = list(dict.fromkeys(ids))
    vids = enrich(ids)
    library_add(vids)
    return {"videos": vids}


# ---------- 내 영상 창고: 한 번이라도 본 영상을 쌓아 두고 다음 검색 때 같이 찾는다 ----------
LIBRARY_FILE = os.path.join(CACHE_DIR, "library.json")


def _load_library():
    try:
        with open(LIBRARY_FILE, encoding="utf-8") as f:
            return json.load(f)
    except Exception:
        return {}


def library_add(vids):
    with _lock:
        lib = _load_library()
        for v in vids:
            lib[v["id"]] = [v["title"], v["published"], v["channelId"]]
        with open(LIBRARY_FILE, "w", encoding="utf-8") as f:
            json.dump(lib, f, ensure_ascii=False)


def library_match(terms, period, limit=150):
    lib = _load_library()
    days = PERIOD_DAYS.get(period)
    since = (datetime.now(timezone.utc) - timedelta(days=days)).strftime("%Y-%m-%d") if days else ""
    terms = [t.lower() for t in terms]
    out = []
    for vid, (title, pub, _ch) in lib.items():
        t = re.sub(r"\s+", "", title).lower()
        if pub >= since and all(w in t for w in terms):
            out.append(vid)
    return out[-limit:]


def library_size():
    return len(_load_library())


def enrich(ids):
    videos = []
    for i in range(0, len(ids), 50):
        res = call("videos", {"part": "snippet,statistics,contentDetails", "id": ",".join(ids[i:i + 50])})
        videos += res.get("items", [])
    ch_ids = list(dict.fromkeys(v["snippet"]["channelId"] for v in videos))
    chs = channel_info(ch_ids)
    shorts = check_shorts([v["id"] for v in videos
                           if parse_duration(v.get("contentDetails", {}).get("duration")) <= SHORTS_SEC])
    now = datetime.now(timezone.utc)
    hist = load_history()
    needs = {(v["snippet"]["channelId"], "short" if shorts.get(v["id"]) else "long") for v in videos}
    bases = channel_base(needs)
    out = []
    for v in videos:
        sn, st = v["snippet"], v.get("statistics", {})
        views = int(st.get("viewCount", 0))
        ch = chs.get(sn["channelId"], {})
        sub, avg = ch.get("subs"), ch.get("avg")
        pub = datetime.strptime(sn["publishedAt"], "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=timezone.utc)
        age = max((now - pub).total_seconds() / 86400, 1)
        thumbs = sn.get("thumbnails", {})
        thumb = (thumbs.get("high") or thumbs.get("medium") or thumbs.get("default") or {}).get("url", "")
        item = {
            "id": v["id"], "title": sn["title"], "channel": sn["channelTitle"],
            "channelId": sn["channelId"], "published": sn["publishedAt"][:10], "age": round(age, 1),
            "thumb": thumb, "views": views, "likes": int(st.get("likeCount", 0) or 0),
            "comments": int(st.get("commentCount", 0) or 0), "subs": sub,
            "chAvg": avg, "chVideos": ch.get("videos"),
            # 기여도 = 조회수 ÷ 채널 평균(채널 총조회수 ÷ 총 영상 수)  — 뷰트랩과 같은 계산
            "contrib": round(views / avg, 2) if avg else None,
            # 성과도: 단순 배수(조회수 ÷ 구독자)와, 등급에 쓰는 지수(조회수 ÷ 구독자^0.85)
            "ratio": round(views / sub, 2) if sub else None,
            "perfIdx": round(views / sub ** PERF_EXP, 2) if sub else None,
            "perDay": round(views / age), "duration": parse_duration(v.get("contentDetails", {}).get("duration")),
            "short": shorts.get(v["id"], False),
        }
        # 개선 기여도 = 조회수 ÷ 그 채널의 최근 일반 영상 50개 조회수 중앙값 (쇼츠는 쇼츠끼리)
        kind = "short" if item["short"] else "long"
        b = bases.get((sn["channelId"], kind)) or {}
        item.update({"base": b.get("med"), "baseKind": kind, "baseN": b.get("n", 0),
                     "contrib2": round(views / b["med"], 2) if b.get("med") else None})
        rg = recent_gain(hist.get(v["id"], []), now.timestamp(), views)
        item["recentDaily"], item["recentDays"] = rg if rg else (None, None)
        exposure(item, hist, now)
        out.append(item)
    save_history(hist, out, now)
    return out


# ---------- 노출확률 ----------
# 뷰트랩: 채널 평균 조회수 × 1.3% 를 '하루 기준 조회수'로 두고, 영상의 최근 하루 조회수 증가가
# 그 몇 배인지로 '지금 알고리즘을 타고 있는지'를 본다. 최근 증가량은 공개 API로 바로 알 수 없어서
# 검색할 때마다 조회수를 기록해 두고, 다음에 다시 보면 그 사이 증가량으로 계산한다.
# 기록이 없고 올린 지 14일 이내면 '조회수 ÷ 경과일'로 추정한다(추정 표시).
EXPO_RATE = 0.013
HISTORY_FILE = os.path.join(CACHE_DIR, "history.json")


def load_history():
    try:
        with open(HISTORY_FILE, encoding="utf-8") as f:
            return json.load(f)
    except Exception:
        return {}


def save_history(hist, items, now):
    """조회수 기록을 덧붙인다. 다른 곳(매일 재기)에서 쓴 기록을 덮지 않도록 파일을 다시 읽어 합친다."""
    ts = int(now.timestamp())
    with _lock:
        cur = load_history()
        for it in items:
            h = cur.setdefault(it["id"], [])
            if not h or ts - h[-1][0] >= 3600:
                h.append([ts, it["views"]])
            del h[:-HISTORY_KEEP]
        with open(HISTORY_FILE, "w", encoding="utf-8") as f:
            json.dump(cur, f)
    hist.clear(); hist.update(cur)


HISTORY_KEEP = 60
GAIN_DAYS = 7


def recent_gain(h, ts, views):
    """최근 하루 조회수 증가: 7일 전에 가장 가까운 기록(최소 20시간 전)과 비교. 기록이 없으면 None"""
    old = [s for s in h if ts - s[0] >= 20 * 3600]
    if not old:
        return None
    t0, v0 = min(old, key=lambda s: abs((ts - s[0]) - GAIN_DAYS * 86400))
    days = (ts - t0) / 86400
    return round(max(views - v0, 0) / days), round(days, 1)


# ---------- 채널 기준: 쇼츠를 뺀 최근 영상 50개 조회수 중앙값 ----------
# 유튜브는 채널마다 '일반 영상만'(UULF…), '쇼츠만'(UUSH…) 모은 재생목록을 둔다.
# 뷰트랩식 채널 평균(총조회수 ÷ 영상 수)은 쇼츠가 섞이고 옛날 영상까지 들어가서 기준이 흔들린다.
BASE_FILE = os.path.join(CACHE_DIR, "channel_base.json")
BASE_DAYS = 7
BASE_MIN_AGE = 7  # 올린 지 7일 안 된 영상은 아직 조회수가 쌓이는 중이라 뺀다


def _median(a):
    s = sorted(a)
    n = len(s)
    return s[n // 2] if n % 2 else (s[n // 2 - 1] + s[n // 2]) / 2


def _fetch_base(cid, kind):
    pl = ("UULF" if kind == "long" else "UUSH") + cid[2:]
    now = datetime.now(timezone.utc)
    ids, token = [], None
    # 하루에 수십 개씩 올리는 뉴스 채널은 최근 50개가 다 7일 안이라, 7일 지난 영상이 나올 때까지 한 쪽 더 본다. 그래도 없으면(하루 수십~수백 개 올리는 방송사) 뷰트랩식 채널 평균으로 대신한다
    for _ in range(2):
        p = {"part": "contentDetails", "playlistId": pl, "maxResults": 50}
        if token:
            p["pageToken"] = token
        try:
            r = call("playlistItems", p)
        except ApiError as e:
            if "한도" in str(e) or "키" in str(e) or "인터넷" in str(e):
                raise
            break  # 재생목록이 없는 채널(영상 없음 등)
        for it in r.get("items", []):
            pub = it.get("contentDetails", {}).get("videoPublishedAt")
            if not pub:
                continue
            age = (now - datetime.strptime(pub[:19], "%Y-%m-%dT%H:%M:%S").replace(tzinfo=timezone.utc)).days
            if age >= BASE_MIN_AGE:
                ids.append(it["contentDetails"]["videoId"])
        token = r.get("nextPageToken")
        if len(ids) >= 50 or not token:
            break
    ids = ids[:50]
    if not ids:
        return {"med": None, "n": 0}
    v = call("videos", {"part": "statistics", "id": ",".join(ids)})
    views = [int(x["statistics"]["viewCount"]) for x in v.get("items", []) if "viewCount" in x.get("statistics", {})]
    return {"med": round(_median(views)) if len(views) >= 3 else None, "n": len(views)}


def channel_base(needs):
    """needs: {(채널ID, 'long'|'short')} → {(채널ID, 종류): {med, n}}. 7일 동안 저장 (채널·종류당 사용량 2)"""
    with _lock:
        try:
            with open(BASE_FILE, encoding="utf-8") as f:
                store = json.load(f)
        except Exception:
            store = {}
    now = time.time()
    out, todo = {}, []
    for cid, kind in needs:
        e = store.get(f"{cid}|{kind}")
        if e and now - e["t"] < BASE_DAYS * 86400:
            out[(cid, kind)] = e
        else:
            todo.append((cid, kind))
    if todo:
        with ThreadPoolExecutor(8) as ex:
            res = list(ex.map(lambda ck: _fetch_base(*ck), todo))
        for ck, r in zip(todo, res):
            r["t"] = now
            out[ck] = r
            store[f"{ck[0]}|{ck[1]}"] = r
        with _lock:
            try:
                with open(BASE_FILE, encoding="utf-8") as f:
                    store = {**json.load(f), **{f"{c}|{k}": out[(c, k)] for c, k in todo}}
            except Exception:
                pass
            with open(BASE_FILE, "w", encoding="utf-8") as f:
                json.dump(store, f)
    return out


# ---------- 스테디셀러: 내 영상 창고를 매일 다시 재서, 오래됐는데 지금도 오르는 영상을 찾는다 ----------
TRACK_FILE = os.path.join(CACHE_DIR, "track.json")


def track():
    """창고의 모든 영상 조회수를 다시 받아 기록 (50개당 사용량 1). 윈도우 예약 작업이 하루 한 번 부른다."""
    ids = list(_load_library().keys())
    now = datetime.now(timezone.utc)
    items = []
    for i in range(0, len(ids), 50):
        r = call("videos", {"part": "statistics", "id": ",".join(ids[i:i + 50])})
        items += [{"id": x["id"], "views": int(x["statistics"]["viewCount"])}
                  for x in r.get("items", []) if "viewCount" in x.get("statistics", {})]
    save_history({}, items, now)
    info = {"last": (now + timedelta(hours=9)).strftime("%Y-%m-%d %H:%M"), "count": len(items)}
    try:
        with open(TRACK_FILE, encoding="utf-8") as f:
            info["first"] = json.load(f).get("first") or info["last"]
    except Exception:
        info["first"] = info["last"]
    with open(TRACK_FILE, "w", encoding="utf-8") as f:
        json.dump(info, f)
    return info


def steady(min_age=365, limit=120):
    """창고에서 올린 지 min_age일 이상이고 최근 하루 증가가 큰 영상을 골라 등급까지 붙인다"""
    lib, hist = _load_library(), load_history()
    now = datetime.now(timezone.utc)
    ts = now.timestamp()
    cut = (now - timedelta(days=min_age)).strftime("%Y-%m-%d")
    cands = []
    for vid, (title, pub, _ch) in lib.items():
        h = hist.get(vid)
        if pub > cut or not h:
            continue
        rg = recent_gain(h[:-1], h[-1][0], h[-1][1]) if len(h) > 1 else None
        if rg and rg[0] > 0:
            cands.append((rg[0], vid))
    cands.sort(reverse=True)
    ids = [v for _, v in cands[:limit]]
    vids = enrich(ids) if ids else []
    try:
        with open(TRACK_FILE, encoding="utf-8") as f:
            info = json.load(f)
    except Exception:
        info = {}
    return {"videos": vids, "track": info, "tracked": sum(1 for v, (_, p, _c) in lib.items() if p <= cut and v in hist)}


def exposure(item, hist, now):
    item.update({"expo": None, "expoDaily": None, "expoEst": False, "expoSince": None})
    base = item["chAvg"] * EXPO_RATE if item.get("chAvg") else None
    if not base:
        return
    ts = now.timestamp()
    prev = [h for h in hist.get(item["id"], []) if ts - h[0] >= 6 * 3600]
    if prev:
        t0, v0 = prev[-1]
        daily = max(item["views"] - v0, 0) / ((ts - t0) / 86400)
        item["expoSince"] = datetime.fromtimestamp(t0, timezone.utc).strftime("%m-%d %H:%M")
    elif item["age"] <= 14:
        daily = item["views"] / item["age"]
        item["expoEst"] = True
    else:
        return
    item["expoDaily"] = round(daily)
    item["expo"] = round(daily / base, 2)


def refresh(ids):
    """화면에 있는 영상들의 조회수만 다시 받아 노출확률을 갱신 (50개당 사용량 1)"""
    if MOCK:
        return {"videos": []}
    vids = enrich(ids)
    library_add(vids)
    return {"videos": vids}


def channel_info(ch_ids):
    """채널별 구독자 수와 평균 조회수(채널 총조회수 ÷ 총 영상 수). 하루 동안 저장한다."""
    with _lock:
        try:
            with open(CHANNEL_CACHE, encoding="utf-8") as f:
                store = json.load(f)
        except Exception:
            store = {}
    now = time.time()
    fresh = {k: store[k] for k in ch_ids if k in store and "avg" in store[k] and now - store[k].get("t", 0) < CHANNEL_CACHE_DAYS * 86400}
    need = [k for k in ch_ids if k not in fresh]
    for i in range(0, len(need), 50):
        res = call("channels", {"part": "statistics", "id": ",".join(need[i:i + 50])})
        for c in res.get("items", []):
            st = c.get("statistics", {})
            vc, n = int(st.get("viewCount", 0)), int(st.get("videoCount", 0))
            fresh[c["id"]] = {
                "t": now, "subs": None if st.get("hiddenSubscriberCount") else int(st.get("subscriberCount", 0)),
                "avg": round(vc / n) if n else None, "videos": n,
            }
    with _lock:
        store.update(fresh)
        with open(CHANNEL_CACHE, "w", encoding="utf-8") as f:
            json.dump(store, f, ensure_ascii=False)
    return fresh


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, *a, **k):
        return None


def check_shorts(ids):
    """youtube.com/shorts/ID 가 그대로 열리면(200) 쇼츠, 일반 주소로 넘어가면(303) 일반 영상. API 사용량 없음."""
    with _lock:
        try:
            with open(SHORTS_CACHE, encoding="utf-8") as f:
                store = json.load(f)
        except Exception:
            store = {}
    opener = urllib.request.build_opener(_NoRedirect)

    def one(vid):
        try:
            r = opener.open(urllib.request.Request("https://www.youtube.com/shorts/" + vid, method="HEAD",
                                                   headers={"User-Agent": "Mozilla/5.0"}), timeout=10)
            return vid, r.status == 200
        except urllib.error.HTTPError as e:
            return vid, False if e.code in (301, 302, 303) else None
        except Exception:
            return vid, None

    need = [i for i in ids if i not in store]
    with ThreadPoolExecutor(16) as ex:
        for vid, res in ex.map(one, need):
            if res is not None:
                store[vid] = res
    with _lock:
        with open(SHORTS_CACHE, "w", encoding="utf-8") as f:
            json.dump(store, f)
    return {i: store.get(i, False) for i in ids}


def title_has(title, kw, mode="any"):
    """제목 조건: any = 키워드 단어 중 하나 이상, all = 모든 단어 (띄어쓰기 무시)"""
    t = re.sub(r"\s+", "", title).lower()
    words = [w.lower() for w in kw.split()]
    return (all if mode == "all" else any)(w in t for w in words)


COMPARE_PAGES = 4   # 관련도순 50개 × 4쪽 = 최대 200개
COMPARE_FEW = 30    # 이보다 적게 잡히면 '결과 적음' 표시 (긴 문장은 API가 0~몇 개만 준다)


def compare(keywords, period="all", top=0, title_mode="none", no_shorts=False):
    """문구별 조회수 합계 (썸네일·제목 후보 비교용). 기본값은 뷰트랩 방식에 맞춘 것:
    뷰트랩 과거 검색 217회 결과 분석(2026-12-04) — 유튜브 관련도 검색 결과를 그대로 모으고(제목 단어 일치 아님),
    기간 제한 없이, 쇼츠 포함, 잡힌 영상 전체(100~320개)의 조회수를 더한다.
    짧은 검색어는 API 4쪽 결과가 뷰트랩 상위 50개 중 42개와 겹쳤다. 긴 문장은 API가 거의 결과를 안 줘서 재현이 안 되므로
    결과가 적으면 few=True로 알린다. top=0이면 전체 합계, 숫자면 조회수 상위 N개만."""
    rows = []
    for kw in keywords:
        data = cached("search", {"q": kw, "period": period, "order": "relevance", "pages": COMPARE_PAGES, "length": "any"},
                      lambda kw=kw: search_videos(kw, period, "relevance", COMPARE_PAGES, "any"))
        vids = korean_only(data["videos"])
        if title_mode in ("any", "all"):
            vids = [v for v in vids if title_has(v["title"], kw, title_mode)]
        if no_shorts:
            vids = [v for v in vids if not v.get("short")]
        vids = sorted(vids, key=lambda v: v["views"], reverse=True)
        if top:
            vids = vids[:top]
        total = sum(v["views"] for v in vids)
        rows.append({
            "keyword": kw, "count": len(vids), "total": total,
            "avg": round(total / len(vids)) if vids else 0,
            "videos": vids, "cached": data.get("cached"), "few": len(vids) < COMPARE_FEW,
        })
    return {"rows": rows}


def mock_search(q, pages):
    rnd = random.Random(q)
    vids = []
    for i in range(30 * pages):
        sub = rnd.choice([3000, 12000, 50000, 230000, 1200000])
        views = int(sub * rnd.uniform(0.05, 6))
        ch_avg = int(sub * rnd.uniform(0.1, 1.5))
        title = f"{q} 테스트 영상 {i + 1}" if i % 3 else f"다른 주제 테스트 영상 {i + 1}"
        vids.append({
            "contrib": round(views / ch_avg, 2), "chAvg": ch_avg, "chVideos": 50, "age": 30,
            "perfIdx": round(views / sub ** PERF_EXP, 2), "expo": rnd.choice([None, 0.3, 1.5, 4, 12]),
            "expoDaily": 1000, "expoEst": i % 2 == 0, "expoSince": None,
            "id": f"mock{i}", "title": title, "channel": f"채널{rnd.randint(1, 9)}",
            "channelId": "x", "published": "2026-11-01", "thumb": "", "views": views,
            "likes": views // 50, "comments": views // 500, "subs": sub, "ratio": round(views / sub, 2),
            "perDay": views // 30, "duration": rnd.choice([45, 500, 900]), "short": i % 5 == 0,
        })
    return {"videos": vids}


# ---------- 웹 서버 ----------
class Handler(BaseHTTPRequestHandler):
    def log_message(self, *a):
        pass

    def send_json(self, obj, code=200):
        body = json.dumps(obj, ensure_ascii=False).encode("utf-8")
        self.send_response(code)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self):
        u = urllib.parse.urlparse(self.path)
        qs = {k: v[0] for k, v in urllib.parse.parse_qs(u.query).items()}
        try:
            if u.path in ("/", "/index.html"):
                with open(os.path.join(BASE, "index.html"), "rb") as f:
                    body = f.read()
                self.send_response(200)
                self.send_header("Content-Type", "text/html; charset=utf-8")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)
            elif u.path == "/api/status":
                self.send_json({"hasKey": bool(load_key()) or MOCK, "mock": MOCK, "quota": read_quota(),
                                "library": library_size()})
            elif u.path == "/api/search":
                q = qs.get("q", "").strip()
                if not q:
                    return self.send_json({"error": "검색어를 입력해 주세요."}, 400)
                p = {"q": q, "period": qs.get("period", "90"), "order": qs.get("order", "relevance"),
                     "pages": int(qs.get("pages", "1")), "length": qs.get("length", "any"),
                     "wide": qs.get("wide") == "1"}
                data = dict(cached("search", p, lambda: search_videos(**p)))
                data["videos"] = korean_only(data["videos"])
                data["quota"] = read_quota()
                self.send_json(data)
            elif u.path == "/api/hot":
                today = (datetime.now(timezone.utc) + timedelta(hours=9)).strftime("%Y-%m-%d")
                mode = qs.get("mode", "trend")
                if mode == "field":
                    kws = [k.strip() for k in qs.get("kws", "").splitlines() if k.strip()][:10]
                    if not kws:
                        return self.send_json({"error": "분야 키워드를 한 줄에 하나씩 넣어 주세요."}, 400)
                    days = int(qs.get("days", "2"))
                    data = cached("hot", {"day": today, "mode": mode, "kws": kws, "days": days},
                                  lambda: hot_field(kws, days))
                    data = dict(data, videos=korean_only(data["videos"]))
                else:
                    cat = qs.get("cat", "0")
                    data = cached("hot", {"day": today, "mode": mode, "cat": cat}, lambda: hot_trend(cat))
                data["day"] = today
                data["quota"] = read_quota()
                self.send_json(data)
            elif u.path == "/api/steady":
                data = steady(int(qs.get("minAge", "365")))
                data["videos"] = korean_only(data["videos"])
                data["quota"] = read_quota()
                self.send_json(data)
            elif u.path == "/api/refresh":
                ids = [i for i in qs.get("ids", "").split(",") if i][:200]
                data = refresh(ids)
                data["quota"] = read_quota()
                self.send_json(data)
            elif u.path == "/api/compare":
                kws = [k.strip() for k in qs.get("q", "").split("\n") if k.strip()][:10]
                if not kws:
                    return self.send_json({"error": "비교할 문구를 한 줄에 하나씩 입력해 주세요."}, 400)
                data = compare(kws, qs.get("period", "all"), int(qs.get("top", "0")),
                               qs.get("titleMode", "none"), qs.get("noShorts") == "1")
                data["quota"] = read_quota()
                self.send_json(data)
            else:
                self.send_json({"error": "없는 주소"}, 404)
        except ApiError as e:
            self.send_json({"error": str(e)}, 400)
        except Exception as e:
            self.send_json({"error": f"알 수 없는 오류: {e}"}, 500)


class Server(ThreadingHTTPServer):
    # 윈도우에서 같은 포트에 두 번 켜지는 것을 막는다 (옛 버전이 요청을 가로채는 문제)
    allow_reuse_address = False


def main():
    if "--track" in sys.argv:
        log = os.path.join(CACHE_DIR, "track.log")
        try:
            info = track()
            msg = f"{info['last']} 영상 {info['count']}개 조회수 기록"
        except Exception as e:
            msg = f"{datetime.now():%Y-%m-%d %H:%M} 실패: {e}"
        print(msg)
        with open(log, "a", encoding="utf-8") as f:
            f.write(msg + "\n")
        return
    url = f"http://127.0.0.1:{PORT}"
    try:
        srv = Server(("127.0.0.1", PORT), Handler)
    except OSError:
        print(f"이미 켜져 있습니다. 브라우저에서 {url} 를 엽니다.")
        print("화면이 예전 그대로면, 켜져 있는 검은 창을 닫고 다시 실행하세요.")
        if "--no-browser" not in sys.argv:
            import webbrowser
            webbrowser.open(url)
        return
    print(f"유튜브 검색 도구 실행 중: {url}  (끄려면 이 창을 닫으세요)")
    if "--no-browser" not in sys.argv:
        import webbrowser
        webbrowser.open(url)
    srv.serve_forever()


if __name__ == "__main__":
    main()
