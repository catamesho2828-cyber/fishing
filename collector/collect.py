"""明石タイラバ釣果 自動収集スクリプト（GitHub Actions で毎日実行）

使い方:
  python collector/collect.py                # 昨日と今日を収集
  python collector/collect.py --month 2026-11  # 1か月分を収集（気象・波の後埋め用）

出力: data/db.json（既存データとマージ。手入力分は消さない）
"""
from __future__ import annotations
import argparse, datetime as dt, hashlib, io, json, os, pathlib, re, sys, time, unicodedata

import requests
from bs4 import BeautifulSoup
import pandas as pd

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent))
import tide as tidemod

ROOT = pathlib.Path(__file__).resolve().parents[1]
DB_PATH = ROOT / "data" / "db.json"
SEEN_PATH = ROOT / "data" / "seen_posts.json"
JST = dt.timezone(dt.timedelta(hours=9))
UA = {"User-Agent": "Mozilla/5.0 (akashi-tairaba-db; personal use)"}

# 気象庁 神戸（兵庫県 prec_no=63, block_no=47770）
JMA = dict(prec_no=63, block_no=47770, name="気象庁 神戸")
# 波: Open-Meteo Marine（明石海峡の西側の海上点。nullなら次の候補）
WAVE_POINTS = [(34.60, 134.95), (34.55, 134.95), (34.50, 135.00)]
# Instagramは利用規約で自動収集が禁止されているため既定でオフ
USE_INSTAGRAM_DIRECT = False
BAD_GUST = 13.0   # 5〜15時の最大瞬間風速(m/s)がこれ以上 & 釣果ゼロ → 悪天候扱い

TAIRABA_WORDS = ("タイラバ", "鯛ラバ", "たいらば", "tairaba", "タイラ")
NOT_TAIRABA = ("タコ便", "タチウオ", "太刀魚", "フグ", "カワハギ", "ジギング便", "ティップラン", "テンヤ", "イカ便", "メバル", "ガシラ")


def get(url, **kw):
    for i in range(3):
        try:
            r = requests.get(url, headers=UA, timeout=30, **kw)
            r.raise_for_status()
            r.encoding = r.apparent_encoding or r.encoding
            return r
        except Exception as e:
            print("  retry", i, url, e, file=sys.stderr)
            time.sleep(3 * (i + 1))
    raise RuntimeError(f"fetch failed: {url}")


# ---------- 文章から数値を抜く ----------
def num(pat, text, cast=int):
    m = re.search(pat, text, re.I)
    return cast(m.group(1)) if m else None

def parse_numbers(text: str) -> dict:
    t = unicodedata.normalize("NFKC", text)
    top = num(r"(?:トップ|TOP|竿頭|ﾄｯﾌﾟ)\s*(?:は|様)?\s*(\d{1,3})\s*(?:枚|匹|尾)", t)
    if top is None and re.search(r"(トップ|TOP|竿頭).{0,6}つ抜け", t, re.I):
        top = 10
    total = num(r"船中\s*(?:合計)?\s*(\d{1,4})\s*(?:枚|匹|尾)", t) or num(r"(?:鯛|真鯛|マダイ)\s*(\d{1,4})\s*枚", t)
    people = num(r"(\d{1,2})\s*(?:名様|名|人)(?:で|乗船|乗り)", t)
    sizes = sizes_from_text(t)
    return dict(top=top, total=total, people=people, max_cm=max(sizes) if sizes else None)


_OTHER = "カレイ|ハマチ|ブリ|メジロ|サワラ|サゴシ|ヒラメ|アコウ|ガシラ|タコ|マゴチ|コチ|イサキ|スズキ|シーバス|アジ|サバ|太刀魚|タチウオ|青物"
_CM = re.compile(r"(\d{2}(?:\.\d)?)\s*(?:cm|センチ|㎝)", re.I)

def sizes_from_text(text: str) -> list[float]:
    """本文からその日に釣れた魚のサイズ(cm)を拾う。ダービー順位・大会の合計・過去の記録・測定ルールなどの定型文は除く"""
    t = unicodedata.normalize("NFKC", text or "")
    t = re.sub(r"※[^\n]*", "", t)
    out = []
    for m in _CM.finditer(t):
        pre, post = t[max(0, m.start() - 15):m.start()], t[m.end():m.end() + 12]
        if re.search(r"\d位\s*\S{0,8}$", pre[-8:]) or re.search(r"[+=＋]\s*$", pre) or re.match(r"\s*[+=]", post):
            continue
        if re.match(r"\s*[(（]\s*\d{1,2}月\d{1,2}日", post) or re.match(r"\s*(以上から|から測定|以上を?測定|以上は測定)", post):
            continue
        if re.match(r"\s*(まで|未満|以下)", post) or re.search(_OTHER, post[:12]) or re.search(_OTHER, pre[-6:]):
            continue
        if re.search(r"(先月|先週|昨日|前回|昨年|去年|これまでの記録)[^\n。]{0,12}$", pre):
            continue
        v = float(m.group(1))
        if 20 <= v <= 110:
            out.append(v)
    return out


def fix_sizes(db: dict) -> None:
    """最大cmの整理：空なら本文から補う。定型文(ダービー順位・他魚・大会合計など)から拾った値は本文から取り直す。
    本文に無い値（Museが入力した値など）はそのまま残す"""
    for day in db.get("days", {}).values():
        for c in day.get("catches") or []:
            s = sizes_from_text(c.get("comment"))
            mx = max(s) if s else None
            raw = [float(x) for x in _CM.findall(unicodedata.normalize("NFKC", c.get("comment") or ""))]
            v = c.get("max_cm")
            if v is None or (float(v) in raw and float(v) not in s):
                c["max_cm"] = mx


def is_tairaba(text: str) -> bool:
    if any(w.lower() in text.lower() for w in TAIRABA_WORDS):
        return True
    return False

def clean_comment(text: str) -> str | None:
    """記事本文を全文保存（改行は残し、サイトの定型部分だけ切る）"""
    t = unicodedata.normalize("NFKC", text or "")
    t = re.sub(r"[ \t\u3000]+", " ", t)
    t = re.sub(r"\n\s*\n+", "\n", t).strip()
    for stop in ("受付時間", "カテゴリ", "アーカイブ", "続きを表示", "このブログの人気記事", "ご予約は", "Copyright"):
        i = t.find(stop)
        if i > 5:
            t = t[:i]
    t = t.strip()
    return t or None


def find_date(text: str, year: int) -> dt.date | None:
    m = re.search(r"(20\d\d)[./年-](\d{1,2})[./月-](\d{1,2})", text)
    if m:
        return dt.date(int(m[1]), int(m[2]), int(m[3]))
    m = re.search(r"(\d{1,2})\s*[月/]\s*(\d{1,2})\s*日?", text)
    if m and 1 <= int(m[1]) <= 12 and 1 <= int(m[2]) <= 31:
        try:
            return dt.date(year, int(m[1]), int(m[2]))
        except ValueError:
            return None
    return None


# ---------- 船ごとの収集 ----------
def shimatoramaru(start: dt.date, end: dt.date) -> list[dict]:
    """島虎丸HP 最新情報一覧 → 各記事。タイトル例: 11月26日タイラバ午前便(島虎丸🟥テント)"""
    out, page = [], 1
    while page <= 30:
        url = "https://shimatoramaru.com/topics.html" + (f"?paginate={page}" if page > 1 else "")
        soup = BeautifulSoup(get(url).text, "html.parser")
        links = [(a.get_text(" ", strip=True), requests.compat.urljoin(url, a["href"]))
                 for a in soup.select("a[href]") if re.search(r"/blog/\d+\.html", a["href"])]
        if not links:
            break
        oldest = None
        today = dt.datetime.now(JST).date()
        for title, href in dict.fromkeys(links):
            d = find_date(title, today.year)
            if d and d > today + dt.timedelta(days=1):  # 年またぎ（1月に12月の記事を見る場合）
                d = d.replace(year=d.year - 1)
            if not d:
                continue
            oldest = d if oldest is None or d < oldest else oldest
            if not (start <= d <= end) or "タイラバ" not in title:
                continue
            body = BeautifulSoup(get(href).text, "html.parser")
            main = body.select_one("article, .blog, .post, main") or body.body or body
            text = main.get_text("\n", strip=True)
            trip = next((t for t in ("午前便", "午後便", "早朝便", "夕マズメ", "チャーター") if t in title), "便")
            has_s, has_w = "島虎丸" in title, "清和丸" in title
            vessel = ("島虎丸・清和丸" if has_s and has_w else
                      "清和丸（島虎丸2号艇）" if has_w else "島虎丸" if has_s else None)
            n = parse_numbers(title + " " + text)
            lines = [l.strip() for l in text.splitlines() if l.strip()]
            # 記事の投稿日時行（例 2026年11月17日 22:19）の直前にある記事タイトル行から後ろが本文
            ts = next((i for i, l in enumerate(lines) if re.match(r"\d{4}年\d{1,2}月\d{1,2}日\s*\d{1,2}:\d{2}", l)), len(lines))
            i0 = next((i for i in range(ts - 1, -1, -1) if re.match(r"\d{1,2}月\d{1,2}日", lines[i]) and ("便" in lines[i] or "タイラバ" in lines[i])), -1)
            body_lines = lines[i0 + 1:ts]
            body_after_title = "\n".join(body_lines)
            out.append(dict(date=d.isoformat(), boat="島虎丸", vessel=vessel, trip=trip, source=href, note=None,
                            comment=clean_comment(body_after_title), top_plus=False, **n))
            time.sleep(1)
        if oldest and oldest < start:
            break
        page += 1
    return out


def murayoshimaru(start: dt.date, end: dt.date) -> list[dict]:
    """釣割の村由丸 釣果ページ（直近分）。本命はInstagram(@murayoshimaru)だが匿名取得不可のため。"""
    url = "https://www.chowari.jp/ship/01373/catch/"
    text = BeautifulSoup(get(url).text, "html.parser").get_text(" ", strip=True)
    out = []
    for seg in text.split("釣行日：")[1:]:
        m = re.match(r"\s*(20\d\d)年(\d{1,2})月(\d{1,2})日", seg)
        if not m:
            continue
        d = dt.date(int(m[1]), int(m[2]), int(m[3]))
        seg = seg.split("続きを表示")[0] if "続きを表示" in seg[:3000] else seg[:3000]
        head = seg[:120]
        if not (start <= d <= end) or not is_tairaba(head):
            continue
        n = parse_numbers(seg)
        if n["top"] is None:
            n["top"] = num(r"竿頭\s*(\d{1,3})\s*匹", seg)
        trip = next((t for t in ("早朝便", "朝便", "午後便", "夕マズメ") if t in head), "タイラバ便")
        body = re.sub(r"^.*?(?:タイラバ|鯛ラバ)[^。]*?便。?", "", seg, count=1)
        out.append(dict(date=d.isoformat(), boat="村由丸", vessel=None, trip=trip, source=url, note=None,
                        comment=clean_comment(body), top_plus=False, **n))
    return out


def instagram_profile(boat: str, user: str, today: dt.date) -> list[dict]:
    """Instagramの公開プロフィール（未ログインで見える最新12件程度）→各投稿ページの本文。
    クラウドからはブロックされることがある（その場合は例外→呼び出し側でHP埋め込みに切替）。"""
    from playwright.sync_api import sync_playwright
    out = []
    with sync_playwright() as p:
        b = p.chromium.launch()
        pg = b.new_page(user_agent=UA["User-Agent"], locale="ja-JP")
        pg.goto(f"https://www.instagram.com/{user}/", wait_until="domcontentloaded", timeout=60000)
        pg.wait_for_timeout(4000)
        links = pg.eval_on_selector_all("a[href*='/p/'],a[href*='/reel/']", "els => [...new Set(els.map(e => e.getAttribute('href')))]")
        links = [l for l in links if l.startswith(f"/{user}/") or l.startswith("/p/") or l.startswith("/reel/")]
        if not links:
            b.close()
            raise RuntimeError("Instagram: 投稿一覧が見えない（ログイン要求/ブロック）")
        for href in links[:15]:
            url = "https://www.instagram.com" + href
            pg.goto(url, wait_until="domcontentloaded", timeout=60000)
            pg.wait_for_timeout(1500)
            desc = pg.eval_on_selector("meta[property='og:description']", "e => e.content") if pg.query_selector("meta[property='og:description']") else ""
            m = re.match(r'\s*([A-Z][a-z]+ \d{1,2}, \d{4})[^:]*?: "(.*)"\.?\s*$', desc or "", re.S)
            if not m:
                continue
            posted = dt.datetime.strptime(m[1], "%B %d, %Y").date()
            cap = m[2]
            if not is_tairaba(cap):
                continue
            n = parse_numbers(cap)
            if n["top"] is None and n["total"] is None and not re.search(r"釣果|ツヌケ|つ抜け|安打|トップ|竿頭", cap):
                continue  # お知らせ等
            d = find_date(cap, posted.year) or posted
            if d > today:
                d = d.replace(year=d.year - 1)
            if n["top"] is None and re.search(r"ツヌケ|つ抜け", cap):
                n["top"] = 10
            trip = next((t for t in ("早朝便", "朝便", "午後便", "夕マズメ", "イベント") if t in cap[:120]), "タイラバ")
            out.append(dict(date=d.isoformat(), boat=boat, vessel=None, trip=trip, source=url,
                            note=None, comment=clean_comment(cap), top_plus=False, **n))
            time.sleep(2)
        b.close()
    return out


def instagram_embed(boat: str, hp_url: str, today: dt.date, seen: dict) -> list[dict]:
    """船HPに埋め込まれたInstagram投稿（画像のalt=キャプション）を読む。
    日付が書かれていない投稿は「初めて見つけた日」をその投稿の日付とみなす。"""
    from playwright.sync_api import sync_playwright
    with sync_playwright() as p:
        b = p.chromium.launch()
        pg = b.new_page(user_agent=UA["User-Agent"], locale="ja-JP")
        pg.goto(hp_url, wait_until="networkidle", timeout=90000)
        pg.mouse.wheel(0, 6000); pg.wait_for_timeout(4000)
        alts = pg.eval_on_selector_all("img", "els => els.filter(e => (e.src||'').includes('cdninstagram') || (e.alt||'').length > 40).map(e => e.alt)")
        b.close()
    out = []
    for cap in dict.fromkeys(a for a in alts if a and len(a) > 20):
        h = hashlib.sha1(cap[:200].encode()).hexdigest()[:16]
        first_seen = seen.setdefault(boat, {}).setdefault(h, today.isoformat())
        if not is_tairaba(cap) or any(w in cap[:40] for w in NOT_TAIRABA):
            continue
        d = find_date(cap, today.year)
        if d and d > today:
            d = d.replace(year=d.year - 1)
        d = d or dt.date.fromisoformat(first_seen)
        n = parse_numbers(cap)
        out.append(dict(date=d.isoformat(), boat=boat, vessel=None, trip="タイラバ", source=hp_url,
                        note=("投稿日推定" if not find_date(cap, today.year) else None),
                        comment=clean_comment(cap), top_plus=False, **n))
    return out


# ---------- Muse が書き込む Google スプレッドシート ----------
SHEET_CSV_URL = os.environ.get("SHEET_CSV_URL", "").strip()
BOAT_NAMES = ("島虎丸", "恵比寿丸", "村由丸", "ステイゴールド")

def _num(v, cast=int):
    m = re.search(r"\d+(?:\.\d+)?", unicodedata.normalize("NFKC", str(v or "")))
    return cast(float(m.group())) if m else None

def sheet_catches(start: dt.date, end: dt.date) -> list[dict]:
    """列: 釣行日, 船, 便, 竿頭, 船中, 人数, 最大cm, 本文, 投稿URL, 追記日時"""
    if not SHEET_CSV_URL:
        print("スプレッドシート: SHEET_CSV_URL 未設定のためスキップ", file=sys.stderr)
        return []
    import csv
    rows = list(csv.DictReader(io.StringIO(get(SHEET_CSV_URL).content.decode("utf-8-sig"))))
    out = []
    for r in rows:
        r = {k.strip(): (v or "").strip() for k, v in r.items() if k}
        d = find_date(r.get("釣行日", ""), end.year)
        if not d or not (start <= d <= end):
            continue
        raw_boat = unicodedata.normalize("NFKC", r.get("船", ""))
        boat = next((b for b in BOAT_NAMES if b in raw_boat or (b == "ステイゴールド" and "stay" in raw_boat.lower())), raw_boat or "不明")
        body = r.get("本文", "")
        if body and not is_tairaba(body + r.get("便", "")) and re.search(r"ジギング|テンヤ|フグ|カワハギ|タコ", body[:80]):
            continue  # 念のため（タイラバ以外が混ざった場合）
        out.append(dict(date=d.isoformat(), boat=boat, vessel=None, trip=r.get("便") or "タイラバ",
                        source=r.get("投稿URL") or None, note="Muse経由（Instagram）",
                        comment=clean_comment(body), top_plus=False,
                        top=_num(r.get("竿頭")), total=_num(r.get("船中")), people=_num(r.get("人数")),
                        max_cm=_num(r.get("最大cm"), float)))
    return out


# ---------- 気象 ----------
def _flat_cols(df):
    return ["".join(str(x) for x in c if "Unnamed" not in str(x)) if isinstance(c, tuple) else str(c) for c in df.columns]

def jma_10min(d: dt.date):
    url = (f"https://www.data.jma.go.jp/stats/etrn/view/10min_s1.php?prec_no={JMA['prec_no']}"
           f"&block_no={JMA['block_no']}&year={d.year}&month={d.month}&day={d.day}&view=")
    df = pd.read_html(io.StringIO(get(url).text), attrs={"id": "tablefix1"})[0]
    cols = _flat_cols(df)
    wi = next(i for i, c in enumerate(cols) if "平均" in c and "風速" in c)
    gi = next(i for i, c in enumerate(cols) if "最大瞬間" in c and "風速" in c)
    f = lambda v: pd.to_numeric(str(v).replace(")", "").replace("]", "").strip(), errors="coerce")
    wind = [f(df.iat[r, wi]) for r in range(len(df))]
    gust = [f(df.iat[r, gi]) for r in range(len(df))]
    di = wi + 1  # 平均風速の右隣が風向（16方位）
    wdir = [str(df.iat[r, di]).strip(" )]") for r in range(len(df))]
    hw, hg, hd = [], [], []
    for h in range(24):
        rows = range(h * 6, h * 6 + 6)
        w = wind[h * 6 + 5] if h * 6 + 5 < len(wind) else None
        g = [gust[r] for r in rows if r < len(gust) and pd.notna(gust[r])]
        hw.append(None if w is None or pd.isna(w) else float(w))
        hg.append(max(g) if g else None)
        dv = wdir[h * 6 + 5] if h * 6 + 5 < len(wdir) else None
        hd.append(dv if dv and re.fullmatch(r"[東西南北]{1,3}|静穏", dv) else None)
    return hw, hg, hd

def jma_daily(year: int, month: int) -> dict:
    url = (f"https://www.data.jma.go.jp/stats/etrn/view/daily_s1.php?prec_no={JMA['prec_no']}"
           f"&block_no={JMA['block_no']}&year={year}&month={month}&day=&view=")
    html = get(url).text
    df = pd.read_html(io.StringIO(html), attrs={"id": "tablefix1"})[0]
    cols = _flat_cols(df)
    ci = next((i for i, c in enumerate(cols) if "天気概況" in c and "昼" in c), None)
    ai = next((i for i, c in enumerate(cols) if "平均風速" in c), None)
    if ci is None or ai is None:
        # 見出しが列名として読めない場合: 表の並び（日,気圧2,降水3,気温3,湿度2,風5,日照,雪2,天気概況2）で取る
        soup = BeautifulSoup(html, "html.parser")
        out = {}
        for tr in soup.select("#tablefix1 tr"):
            tds = [td.get_text(strip=True) for td in tr.find_all("td")]
            if len(tds) >= 21 and tds[0].isdigit():
                out[int(tds[0])] = dict(sky=tds[19] or None,
                                        wind_avg=pd.to_numeric(tds[11].strip(" )]"), errors="coerce"))
        if not out:
            raise RuntimeError("日別値の表を読めませんでした")
        return out
    out = {}
    for r in range(len(df)):
        day = pd.to_numeric(df.iat[r, 0], errors="coerce")
        if pd.isna(day):
            continue
        out[int(day)] = dict(sky=str(df.iat[r, ci]).strip() if pd.notna(df.iat[r, ci]) else None,
                             wind_avg=pd.to_numeric(str(df.iat[r, ai]).strip(" )]"), errors="coerce"))
    return out

def _marine_var(var: str, start: dt.date, end: dt.date) -> dict:
    """Open-Meteo Marine の1変数を {日付: [1〜24時]} で返す（海上点の候補を順に試す）"""
    for lat, lon in WAVE_POINTS:
        r = get("https://marine-api.open-meteo.com/v1/marine", params=dict(
            latitude=lat, longitude=lon, hourly=var, timezone="Asia/Tokyo",
            start_date=start.isoformat(), end_date=(end + dt.timedelta(days=1)).isoformat()))
        j = r.json().get("hourly", {})
        vals = j.get(var) or []
        if any(v is not None for v in vals):
            res = {}
            for t, v in zip(j["time"], vals):
                day, hh = dt.date.fromisoformat(t[:10]), int(t[11:13])
                if hh == 0:  # 0時は前日の24時として扱う
                    day, hh = day - dt.timedelta(days=1), 24
                res.setdefault(day.isoformat(), [None] * 24)[hh - 1] = v
            return res
    return {}

def waves(start: dt.date, end: dt.date) -> dict:
    return _marine_var("wave_height", start, end)

def sea_temp(start: dt.date, end: dt.date) -> dict:
    return _marine_var("sea_surface_temperature", start, end)


# ---------- 潮流: 第五管区海上保安本部 明石海峡（2号灯浮標付近）推算 ----------
CURRENT_URL = "https://www1.kaiho.mlit.go.jp/KAN5/tyouryuu/txt/aks{ymd}.csv"  # 10分毎, kn, ＋西北西流 −東南東流

def tidal_current(d: dt.date) -> dict | None:
    rows = []
    for line in get(CURRENT_URL.format(ymd=d.strftime("%Y%m%d"))).text.splitlines():
        m = re.match(r"\s*\d{4}-\d{2}-\d{2} (\d{2}):(\d{2}),\s*(-?\d+(?:\.\d+)?)", line)
        if m:
            rows.append((int(m[1]) * 60 + int(m[2]), float(m[3])))
    if len(rows) < 100:
        return None
    by_min = dict(rows)
    hourly = [by_min.get(h * 60) for h in range(1, 25)]
    turns = []  # 転流（符号が変わる時刻を直線補間）
    for (t0, v0), (t1, v1) in zip(rows, rows[1:]):
        if v0 == 0 or (v0 > 0) != (v1 > 0) and v1 != 0:
            tm = t0 if v0 == 0 else t0 + (t1 - t0) * abs(v0) / (abs(v0) + abs(v1))
            if not turns or tm - turns[-1] > 60:
                turns.append(round(tm))
    peaks = []  # 各流れの最強
    seg = []
    for t, v in rows + [(9999, 0.0)]:
        if seg and (v == 0 or (v > 0) != (seg[0][1] > 0)):
            tp, vp = max(seg, key=lambda x: abs(x[1]))
            if abs(vp) >= 0.3 and tp not in (rows[0][0], rows[-1][0]):  # 日の端で切れた流れは除く
                peaks.append({"time": f"{tp // 60:02d}:{tp % 60:02d}", "kn": vp, "dir": "西流" if vp > 0 else "東流"})
            seg = []
        if v != 0:
            seg.append((t, v))
    return {"source": "海上保安庁 明石海峡潮流推算（2号灯浮標付近）", "hourly": hourly,
            "turns": [f"{t // 60:02d}:{t % 60:02d}" for t in turns if t < 1440],
            "peaks": peaks, "max_abs": max(abs(v) for _, v in rows)}


# ---------- マージ ----------
def load_json(p, default):
    return json.loads(p.read_text(encoding="utf-8")) if p.exists() else default

def merge(db, catches, weather_by_day, tides=None, currents=None):
    for date, cu in (currents or {}).items():
        db["days"].setdefault(date, {"weather": None, "catches": [], "status": "no_info"})["current"] = cu
    for date, t in (tides or {}).items():
        db["days"].setdefault(date, {"weather": None, "catches": [], "status": "no_info"})["tide"] = t
    for date, w in weather_by_day.items():
        day = db["days"].setdefault(date, {"weather": None, "catches": [], "status": "no_info"})
        old = day.get("weather") or {}
        if w.get("hourly", {}).get("wave") is None and old.get("hourly", {}).get("wave"):
            w["hourly"]["wave"] = old["hourly"]["wave"]
        day["weather"] = {**old, **{k: v for k, v in w.items() if v is not None}}
    for c in catches:
        date = c.pop("date")
        day = db["days"].setdefault(date, {"weather": None, "catches": [], "status": "no_info"})
        def norm(u):  # Instagramは /ユーザー名/p/ID/ と /p/ID/ を同一視
            m = re.search(r"instagram\.com/(?:[^/]+/)?(?:p|reel)/([\w-]+)", u or "")
            return "ig:" + m.group(1) if m else u
        kf = lambda x: (x["boat"], norm(x.get("source"))) if any(t in (x.get("source") or "") for t in ("/blog/", "instagram.com/")) else (x["boat"], x.get("vessel"), x["trip"], x.get("source"))
        exist = next((x for x in day["catches"] if kf(x) == kf(c)
                      or norm(c.get("source")) in {norm(u) for u in x.get("alt_sources", [])}), None) or next(
            (x for x in day["catches"] if x["boat"] == c["boat"] and c.get("top") is not None
             and (x.get("top"), x.get("total")) == (c.get("top"), c.get("total"))), None)
        if exist:  # 手入力の値は残し、空欄だけ埋める
            for k, v in c.items():
                if exist.get(k) is None and v is not None:
                    exist[k] = v
            if c.get("comment"):  # 本文は最新の取得結果で置き換え（抜粋→全文、抽出改善の反映）
                exist["comment"], exist["comment_partial"] = c["comment"], False
        else:
            day["catches"].append(c)
    for date, day in db["days"].items():
        hg = (day.get("weather") or {}).get("hourly", {}).get("gust") or []
        g = max([x for x in hg[4:15] if x is not None], default=0)
        day["status"] = "reported" if day["catches"] else ("bad_weather" if g >= BAD_GUST else "no_info")


def _ig_code(u):
    m = re.search(r"instagram\.com/(?:[^/]+/)?(?:p|reel)/([\w-]+)", u or "")
    return m.group(1) if m else None


def purge_moved_sheet_rows(db):
    """Museのシートで釣行日が直された投稿は、古い日付側の記録を消す"""
    if not SHEET_CSV_URL:
        return
    try:
        rows = sheet_catches(dt.date(2000, 1, 1), dt.date(2100, 1, 1))
    except Exception as e:
        print("シート再確認: 失敗", e, file=sys.stderr); return
    where = {}
    for r in rows:
        if _ig_code(r["source"]):
            where.setdefault(_ig_code(r["source"]), set()).add(r["date"])
    removed = 0
    for date, day in db["days"].items():
        keep = []
        for c in day["catches"]:
            code = _ig_code(c.get("source"))
            if code in where and date not in where[code] and not c.get("alt_sources"):
                removed += 1
                continue
            keep.append(c)
        day["catches"] = keep
    if removed:
        print(f"シートで日付が直された {removed} 件を古い日付から削除")


def _trip_key(trip: str) -> str:
    t = trip or ""
    return "夕" if "夕" in t else ("午後" if "午後" in t else "午前")


def _src_type(u: str) -> str:
    u = u or ""
    return "ig" if "instagram.com" in u else ("hp" if "/blog/" in u or "staygold" in u or "ebisumaru" in u else ("chowari" if "chowari" in u else "other"))


def reconcile_same_trips(db):
    """同じ日・同じ船・同じ時間帯の便が、HPとInstagram（Muse）など複数の取得元から入っていたら1件にまとめる"""
    merged = 0
    for date, day in db["days"].items():
        groups = {}
        for c in day["catches"]:
            groups.setdefault((c["boat"], _trip_key(c.get("trip"))), []).append(c)
        out = []
        for (boat, tk), lst in groups.items():
            by_type = {}
            for c in lst:
                by_type.setdefault(_src_type(c.get("source")), []).append(c)
            if len(by_type) < 2:
                out += lst
                continue
            order = ["hp", "chowari", "ig", "other"]
            base_t = max(by_type, key=lambda t: (len(by_type[t]), -order.index(t)))
            base = list(by_type[base_t])
            for t, others in by_type.items():
                if t == base_t:
                    continue
                used = set()
                for o in others:
                    tgt = next((b for i, b in enumerate(base) if i not in used and o.get("top") is not None and b.get("top") == o.get("top")), None)
                    if tgt is None:
                        tgt = next((b for i, b in enumerate(base) if i not in used and b.get("top") is None), None)
                    if tgt is None:
                        tgt = next((b for i, b in enumerate(base) if i not in used), None)
                    if tgt is None:  # 取得元の側にしかない便
                        base.append(o); used.add(len(base) - 1)
                        continue
                    used.add(base.index(tgt))
                    for k in ("top", "total", "people", "max_cm"):
                        if tgt.get(k) is None and o.get(k) is not None:
                            tgt[k] = o[k]
                    if not tgt.get("comment") and o.get("comment"):
                        tgt["comment"] = o["comment"]
                    alts = tgt.setdefault("alt_sources", [])
                    for u in [o.get("source")] + o.get("alt_sources", []):
                        if u and u not in alts and u != tgt.get("source"):
                            alts.append(u)
                    merged += 1
            out += base
        day["catches"] = out
    if merged:
        print(f"複数の取得元に載っていた便を {merged} 件まとめた")


def month_range(ym: str, today: dt.date):
    y, m = map(int, ym.split("-"))
    start = dt.date(y, m, 1)
    end = min(dt.date(y + (m == 12), m % 12 + 1, 1) - dt.timedelta(days=1), today)
    return start, end


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--month", help="YYYY-MM（カンマ区切りで複数、YYYY-MM..YYYY-MM で範囲）")
    ap.add_argument("--skip-catches", action="store_true")
    a = ap.parse_args()
    today = dt.datetime.now(JST).date()
    ranges = []
    if a.month:
        for part in [x.strip() for x in a.month.split(",") if x.strip()]:
            if ".." in part:
                s0, s1 = part.split("..")
                y, m = map(int, s0.split("-")); y1, m1 = map(int, s1.split("-"))
                while (y, m) <= (y1, m1):
                    ranges.append(month_range(f"{y}-{m:02d}", today))
                    y, m = (y + 1, 1) if m == 12 else (y, m + 1)
            else:
                ranges.append(month_range(part, today))
    else:
        ranges = [(today - dt.timedelta(days=1), today)]

    db = load_json(DB_PATH, {"updated": None, "boats": ["島虎丸", "恵比寿丸", "村由丸", "ステイゴールド"], "days": {}})
    seen = load_json(SEEN_PATH, {})
    for start, end in ranges:
        print(f"=== {start} 〜 {end} ===")
        collect_range(db, seen, start, end, today, a.skip_catches)
    purge_moved_sheet_rows(db)
    reconcile_same_trips(db)
    merge(db, [], {})  # 状態（釣果あり/荒天/情報なし）を付け直す
    save(db, seen)


def collect_range(db, seen, start, end, today, skip_catches):
    catches = []
    if not skip_catches:
        def ig_or_embed(boat, user, hp):
            if SHEET_CSV_URL:  # Instagram分は Muse がシートに書くのでそちらを使う
                return []
            if not USE_INSTAGRAM_DIRECT:  # 規約上、Instagramの自動取得は行わない（HP埋め込みのみ）
                return instagram_embed(boat, hp, today, seen) if hp else []
            try:
                return instagram_profile(boat, user, today)
            except Exception as e:
                print(f"{boat}: Instagram直接は不可 → HP埋め込みで代替 ({e})", file=sys.stderr)
                return instagram_embed(boat, hp, today, seen) if hp else []
        jobs = [
            ("島虎丸", lambda: shimatoramaru(start, end)),
            ("Instagram(Muse→シート)", lambda: sheet_catches(start, end)),
            ("村由丸(IG)", lambda: ig_or_embed("村由丸", "murayoshimaru", None)),
            ("村由丸(釣割)", lambda: murayoshimaru(start, end)),
            ("ステイゴールド", lambda: ig_or_embed("ステイゴールド", "akashi_staygold", "https://www.akashi-staygold.com/")),
            ("恵比寿丸", lambda: ig_or_embed("恵比寿丸", "akashiebisumaru", "https://www.akashi-ebisumaru.com/")),
        ]
        for name, fn in jobs:
            try:
                got = [c for c in fn() if start.isoformat() <= c["date"] <= end.isoformat()]
                print(f"{name}: {len(got)}件")
                catches += got
            except Exception as e:  # 1隻失敗しても他は続ける
                print(f"{name}: 失敗 {e}", file=sys.stderr)

    weather = {}
    currents = {}
    try:
        wv = waves(start, end)
    except Exception as e:
        print("波: 失敗", e, file=sys.stderr); wv = {}
    try:
        sst = sea_temp(start, end)
    except Exception as e:
        print("水温: 失敗", e, file=sys.stderr); sst = {}
    months = sorted({(d.year, d.month) for d in (start + dt.timedelta(n) for n in range((end - start).days + 1))})
    daily = {}
    for y, m in months:
        try:
            daily[(y, m)] = jma_daily(y, m)
        except Exception as e:
            print("日別気象: 失敗", e, file=sys.stderr)
    d = start
    while d <= end:
        try:
            try:
                cur = tidal_current(d)
            except Exception as e:
                print("潮流: 失敗", d, e, file=sys.stderr); cur = None
            if cur:
                currents[d.isoformat()] = cur
            hw, hg, hd = jma_10min(d)
            dd = daily.get((d.year, d.month), {}).get(d.day, {})
            weather[d.isoformat()] = dict(
                source=JMA["name"], sky=dd.get("sky"),
                wind_avg=None if dd.get("wind_avg") is None or pd.isna(dd.get("wind_avg")) else float(dd["wind_avg"]),
                gust_max=max([x for x in hg if x is not None], default=None),
                sst_avg=(round(sum(x for x in sst.get(d.isoformat(), []) if x is not None) / max(1, len([x for x in sst.get(d.isoformat(), []) if x is not None])), 1)
                         if any(x is not None for x in sst.get(d.isoformat(), [])) else None),
                hourly=dict(hour=list(range(1, 25)), wind=hw, gust=hg, wdir=hd,
                            wave=wv.get(d.isoformat()), sst=sst.get(d.isoformat())))
        except Exception as e:
            print("10分値: 失敗", d, e, file=sys.stderr)
        d += dt.timedelta(days=1)
        time.sleep(1)

    tides = {}
    try:
        raw = {}
        for y in sorted({start.year, end.year, (end + dt.timedelta(days=1)).year}):
            raw.update(tidemod.parse_lines(get(tidemod.URL.format(year=y, st=tidemod.STATION)).text.splitlines()))
        tides = tidemod.build_days(raw, [start + dt.timedelta(n) for n in range((end - start).days + 1)])
    except Exception as e:
        print("潮汐: 失敗", e, file=sys.stderr)

    merge(db, catches, weather, tides, currents)


def save(db, seen):
    fix_sizes(db)
    db["days"] = dict(sorted(db["days"].items()))
    db["updated"] = dt.datetime.now(JST).isoformat(timespec="seconds")
    DB_PATH.parent.mkdir(parents=True, exist_ok=True)
    DB_PATH.write_text(json.dumps(db, ensure_ascii=False, indent=1), encoding="utf-8")
    (DB_PATH.parent / "db.js").write_text("window.DB_JS=" + json.dumps(db, ensure_ascii=False) + ";", encoding="utf-8")
    SEEN_PATH.write_text(json.dumps(seen, ensure_ascii=False, indent=1), encoding="utf-8")
    print("saved", DB_PATH, len(db["days"]), "days")


if __name__ == "__main__":
    main()
