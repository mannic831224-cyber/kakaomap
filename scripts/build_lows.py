"""신저가 단지 데이터 생성기 (부둥부둥 카카오맵)

국토교통부 아파트 매매 실거래가 상세 API로 서울 25개 구 + 경기 주요 7곳의
최근 37개월 거래를 모으고, 최근 30일 계약 거래 중
'같은 단지·같은 전용면적의 직전 1년 최저가보다 낮은 거래'를 신저가로 뽑는다.
결과: lows.json  (GitHub Actions에서 매주 실행)
"""
import datetime as dt
import json
import os
import sys
import time
import urllib.parse
import urllib.request
import xml.etree.ElementTree as ET
from collections import defaultdict

API = "https://apis.data.go.kr/1613000/RTMSDataSvcAptTradeDev/getRTMSDataSvcAptTradeDev"
ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
RAW = os.path.join(ROOT, "data", "raw")
OUT = os.path.join(ROOT, "lows.json")

REGIONS = {
    "11110": ("서울", "종로구"), "11140": ("서울", "중구"), "11170": ("서울", "용산구"),
    "11200": ("서울", "성동구"), "11215": ("서울", "광진구"), "11230": ("서울", "동대문구"),
    "11260": ("서울", "중랑구"), "11290": ("서울", "성북구"), "11305": ("서울", "강북구"),
    "11320": ("서울", "도봉구"), "11350": ("서울", "노원구"), "11380": ("서울", "은평구"),
    "11410": ("서울", "서대문구"), "11440": ("서울", "마포구"), "11470": ("서울", "양천구"),
    "11500": ("서울", "강서구"), "11530": ("서울", "구로구"), "11545": ("서울", "금천구"),
    "11560": ("서울", "영등포구"), "11590": ("서울", "동작구"), "11620": ("서울", "관악구"),
    "11650": ("서울", "서초구"), "11680": ("서울", "강남구"), "11710": ("서울", "송파구"),
    "11740": ("서울", "강동구"),
    "41135": ("경기", "성남시 분당구"), "41290": ("경기", "과천시"), "41210": ("경기", "광명시"),
    "41450": ("경기", "하남시"), "41117": ("경기", "수원시 영통구"), "41465": ("경기", "용인시 수지구"),
    "41173": ("경기", "안양시 동안구"),
}
SIDO_FULL = {"서울": "서울특별시", "경기": "경기도"}

HISTORY_MONTHS = 37      # 최고가 비교용 (약 3년)
REFRESH_MONTHS = 3       # 늦게 신고되는 거래 반영을 위해 최근 3개월은 매번 다시 받음
RECENT_DAYS = 30         # 신저가 판정 대상: 최근 30일 계약
LOOKBACK_DAYS = 365      # 직전 1년 최저가
MIN_PRIOR = 2            # 직전 1년 거래가 최소 2건 이상일 때만 판정


def months_back(today, n):
    y, m = today.year, today.month
    out = []
    for _ in range(n):
        out.append(f"{y}{m:02d}")
        m -= 1
        if m == 0:
            y, m = y - 1, 12
    return out


def key_param(key):
    # 인코딩된 키(%가 들어간 것)는 그대로, 디코딩 키는 URL 인코딩
    return key if "%" in key else urllib.parse.quote(key, safe="")


def fetch_month(key, lawd, ym):
    rows, page = [], 1
    while True:
        url = (f"{API}?serviceKey={key_param(key)}&LAWD_CD={lawd}&DEAL_YMD={ym}"
               f"&numOfRows=1000&pageNo={page}")
        for attempt in range(4):
            try:
                with urllib.request.urlopen(url, timeout=30) as r:
                    body = r.read()
                break
            except Exception as e:  # 일시 오류 재시도
                if attempt == 3:
                    raise
                time.sleep(2 + attempt * 3)
        root = ET.fromstring(body)
        code = (root.findtext(".//resultCode") or "").strip()
        if code not in ("000", "00", ""):
            raise RuntimeError(f"API 오류 {lawd} {ym}: {code} {root.findtext('.//resultMsg')}")
        items = root.findall(".//item")
        for it in items:
            g = lambda t: (it.findtext(t) or "").strip()
            rows.append({
                "seq": g("aptSeq"), "nm": g("aptNm"), "umd": g("umdNm"), "jibun": g("jibun"),
                "ar": g("excluUseAr"), "amt": g("dealAmount"), "y": g("dealYear"),
                "m": g("dealMonth"), "d": g("dealDay"), "fl": g("floor"), "by": g("buildYear"),
                "cx": g("cdealType"), "gbn": g("dealingGbn"),
            })
        total = int(root.findtext(".//totalCount") or 0)
        if page * 1000 >= total or not items:
            return rows
        page += 1


def load_raw(key, lawd, ym, refresh):
    path = os.path.join(RAW, f"{lawd}_{ym}.json")
    if os.path.exists(path) and not refresh:
        with open(path, encoding="utf-8") as f:
            return json.load(f)
    rows = fetch_month(key, lawd, ym)
    os.makedirs(RAW, exist_ok=True)
    with open(path, "w", encoding="utf-8") as f:
        json.dump(rows, f, ensure_ascii=False, separators=(",", ":"))
    time.sleep(0.15)
    return rows


def to_deal(r):
    try:
        price = int(r["amt"].replace(",", ""))
        area = float(r["ar"])
        date = dt.date(int(r["y"]), int(r["m"]), int(r["d"]))
    except (ValueError, KeyError):
        return None
    if r.get("cx", "").upper() == "O":   # 계약 해제
        return None
    if "직거래" in r.get("gbn", ""):        # 직거래 제외
        return None
    return {**r, "price": price, "area": area, "date": date}


def detect(deals_by_region, today):
    recent_from = today - dt.timedelta(days=RECENT_DAYS)
    out = []
    for lawd, deals in deals_by_region.items():
        sido, sgg = REGIONS[lawd]
        groups = defaultdict(list)
        for d in deals:
            k = (d["seq"] or f'{d["umd"]}|{d["jibun"]}|{d["nm"]}', round(d["area"]))
            groups[k].append(d)
        for (_, area_key), g in groups.items():
            g.sort(key=lambda x: x["date"])
            best = None
            for d in g:
                if d["date"] < recent_from:
                    continue
                prior = [p for p in g if d["date"] - dt.timedelta(days=LOOKBACK_DAYS) <= p["date"] < d["date"]]
                if len(prior) < MIN_PRIOR:
                    continue
                low = min(prior, key=lambda p: p["price"])
                if d["price"] >= low["price"]:
                    continue
                hist = [p for p in g if p["date"] < d["date"]]
                peak = max(hist, key=lambda p: p["price"])
                rec = {
                    "sido": sido, "sgg": sgg, "lawd": lawd, "name": d["nm"], "umd": d["umd"],
                    "jibun": d["jibun"],
                    "addr": f'{SIDO_FULL[sido]} {sgg} {d["umd"]} {d["jibun"]}'.strip(),
                    "area": round(d["area"], 2), "pyeong": round(d["area"] * 1.33 / 3.3058),
                    "price": d["price"], "date": d["date"].isoformat(), "floor": d["fl"],
                    "built": d["by"],
                    "prevLow": low["price"], "prevLowDate": low["date"].isoformat(),
                    "peak": peak["price"], "peakDate": peak["date"].isoformat(),
                    "vsLow": round((d["price"] - low["price"]) / low["price"] * 100, 1),
                    "vsPeak": round((d["price"] - peak["price"]) / peak["price"] * 100, 1),
                    "priorCount": len(prior),
                }
                # 같은 단지·평형에서 최근 30일 신저가가 여러 건이면 가장 낮은 것 하나만
                if best is None or rec["price"] < best["price"]:
                    best = rec
            if best:
                out.append(best)
    out.sort(key=lambda r: r["vsPeak"])
    return out


def main():
    key = os.environ.get("DATA_GO_KR_KEY", "").strip()
    if not key:
        sys.exit("DATA_GO_KR_KEY 가 설정되지 않았습니다")
    today = (dt.datetime.utcnow() + dt.timedelta(hours=9)).date()
    months = months_back(today, HISTORY_MONTHS)
    deals_by_region, calls = {}, 0
    for lawd in REGIONS:
        deals = []
        for i, ym in enumerate(months):
            rows = load_raw(key, lawd, ym, refresh=i < REFRESH_MONTHS)
            deals += [d for d in (to_deal(r) for r in rows) if d]
        deals_by_region[lawd] = deals
        print(f"{lawd} {REGIONS[lawd][1]}: {len(deals)}건", flush=True)
    lows = detect(deals_by_region, today)
    meta = {
        "generated": dt.datetime.utcnow().replace(microsecond=0).isoformat() + "Z",
        "asOf": today.isoformat(),
        "recentFrom": (today - dt.timedelta(days=RECENT_DAYS)).isoformat(),
        "rule": "최근 30일 계약 거래 중 같은 단지·같은 전용면적의 직전 1년 최저가보다 낮은 거래 (직전 1년 거래 2건 이상, 해제·직거래 제외)",
        "count": len(lows),
        "regions": [{"lawd": k, "sido": v[0], "sgg": v[1]} for k, v in REGIONS.items()],
    }
    with open(OUT, "w", encoding="utf-8") as f:
        json.dump({"meta": meta, "lows": lows}, f, ensure_ascii=False, indent=0)
    print(f"신저가 {len(lows)}건 → lows.json")


if __name__ == "__main__":
    main()
