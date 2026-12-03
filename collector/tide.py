"""潮汐: 気象庁 潮位表（明石 AK）のテキスト版を読む + 月齢から潮名を出す
テキスト形式（1日1行・136文字）:
  1-72   毎時潮位 0〜23時（3桁×24, cm）
  73-78  年月日（2桁×3）
  79-80  地点記号
  81-108 満潮 時刻(4桁)+潮位(3桁) ×4
  109-136 干潮 同上 ×4   （欠測/なしは 9999 999）
"""
from __future__ import annotations
import datetime as dt
import ephem

STATION = "AK"  # 明石
URL = "https://www.data.jma.go.jp/kaiyou/data/db/tide/suisan/txt/{year}/{st}.txt"

# 月齢(整数) → 潮名（一般的な対応表）
TIDE_NAMES = ["大潮", "大潮", "大潮", "中潮", "中潮", "中潮", "中潮", "小潮", "小潮", "小潮",
              "長潮", "若潮", "中潮", "中潮", "大潮", "大潮", "大潮", "大潮", "中潮", "中潮",
              "中潮", "中潮", "小潮", "小潮", "小潮", "長潮", "若潮", "中潮", "中潮", "大潮"]


def moon_age(d: dt.date) -> float:
    """その日の正午(JST)の月齢"""
    noon_utc = ephem.Date(dt.datetime(d.year, d.month, d.day, 3, 0))
    prev_new = ephem.previous_new_moon(noon_utc)
    return float(noon_utc - prev_new)


def tide_name(d: dt.date) -> str:
    return TIDE_NAMES[min(29, int(moon_age(d) + 0.5) % 30)]


def _events(s: str):
    out = []
    for k in range(4):
        t, h = s[k * 7:k * 7 + 4], s[k * 7 + 4:k * 7 + 7]
        if t.strip() == "9999":
            continue
        hh, mm = int(t[:2]), int(t[2:])
        out.append({"time": f"{hh:02d}:{mm:02d}", "cm": int(h)})
    return out


def parse_lines(lines) -> dict:
    """{ 'YYYY-MM-DD': {'h0_23': [...], 'high': [...], 'low': [...]} }"""
    raw = {}
    for ln in lines:
        ln = ln.rstrip("\n")
        if len(ln) < 136:
            continue
        y, m, d = (int(ln[72 + i * 2:74 + i * 2]) for i in range(3))
        date = dt.date(2000 + y, m, d)
        raw[date] = {
            "h0_23": [int(ln[i * 3:i * 3 + 3]) for i in range(24)],
            "high": _events(ln[80:108]),
            "low": _events(ln[108:136]),
        }
    return raw


def build_days(raw: dict, dates) -> dict:
    """1〜24時表示（風グラフと同じ軸）に合わせた潮汐データ"""
    out = {}
    for d in dates:
        r = raw.get(d)
        if not r:
            continue
        nxt = raw.get(d + dt.timedelta(days=1))
        hourly = r["h0_23"][1:] + [nxt["h0_23"][0] if nxt else None]
        out[d.isoformat()] = {
            "source": "気象庁 潮位表 明石",
            "name": tide_name(d),
            "moon_age": round(moon_age(d), 1),
            "high": r["high"], "low": r["low"],
            "hourly": hourly,
        }
    return out
