"""
부동산 실거래가 조회 앱 - 프록시 서버 (로컬 실행 / 클라우드 배포 겸용)

- k-skill-proxy.nomadamas.org : 실거래가/전월세 조회 (CORS 미지원 -> 이 서버가 중계)
- rt.molit.go.kr              : 국토교통부 공식 시도/시군구/읍면동 목록 (지역 계층 선택용)

로컬 실행:
    python server.py
    브라우저에서 http://localhost:8787 접속.

클라우드 배포 (Render 등):
    HOST/PORT 환경변수를 플랫폼이 자동으로 넣어주므로 별도 설정 없이
    시작 명령 `python server.py` 만 지정하면 된다.
"""

import http.cookiejar
import json
import os
import time
import urllib.parse
import urllib.request
import urllib.error
from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import datetime
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from zoneinfo import ZoneInfo

PROXY_BASE = "https://k-skill-proxy.nomadamas.org"
MOLIT_BASE = "https://rt.molit.go.kr"
MOLIT_LANDING = f"{MOLIT_BASE}/pt/xls/xls.do"
MOLIT_UA = "k-skill-real-estate-search/1"

HOST = os.environ.get("HOST", "0.0.0.0")
PORT = int(os.environ.get("PORT", 8787))
STATIC_DIR = Path(__file__).parent

ASSET_TYPES = {"apartment", "officetel"}
DEAL_TYPES = {"trade", "rent"}
HISTORY_MONTHS_CHOICES = {12, 36, 60}
COMPLEXES_LOOKBACK_MONTHS = 6


def current_ymd() -> str:
    now = datetime.now(ZoneInfo("Asia/Seoul"))
    return f"{now.year:04d}{now.month:02d}"

# 시도/시군구/읍면동 목록은 자주 바뀌지 않으므로 짧게 캐시한다.
_region_cache: dict[str, tuple[float, bytes]] = {}
_REGION_CACHE_TTL = 3600.0


def fetch_bytes(url: str, data: bytes | None = None, headers: dict | None = None, timeout: int = 15):
    req = urllib.request.Request(url, data=data, headers=headers or {}, method="POST" if data is not None else "GET")
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        return resp.status, resp.read()


# MOLIT(rt.molit.go.kr)는 세션 쿠키 없이 바로 데이터 엔드포인트를 두드리면 봇 방지 로직에
# 걸려 요청이 막힐 때가 있다(공식 스크립트도 먼저 랜딩 페이지를 받아 쿠키를 확보한다).
# 이 서버 프로세스 전체가 쿠키 하나를 공유하는 opener를 두고, 첫 호출 때만 랜딩 페이지를 받는다.
_molit_opener = urllib.request.build_opener(urllib.request.HTTPCookieProcessor(http.cookiejar.CookieJar()))
_molit_session_ready = False


def _molit_request(url: str, signgu_code: str, timeout: int = 15) -> bytes:
    global _molit_session_ready
    if not _molit_session_ready:
        try:
            landing_req = urllib.request.Request(MOLIT_LANDING, headers={"User-Agent": MOLIT_UA})
            with _molit_opener.open(landing_req, timeout=timeout) as resp:
                resp.read()
        except Exception:
            pass  # 세션 확보에 실패해도 본 요청은 일단 시도한다
        _molit_session_ready = True

    headers = {"User-Agent": MOLIT_UA, "Referer": MOLIT_LANDING, "Content-Type": "application/x-www-form-urlencoded"}
    payload = urllib.parse.urlencode({"signguCode": signgu_code}).encode("ascii")
    req = urllib.request.Request(url, data=payload, headers=headers, method="POST")
    with _molit_opener.open(req, timeout=timeout) as resp:
        return resp.read()


def fetch_molit_list(signgu_code: str, cache_key: str) -> list:
    cached = _region_cache.get(cache_key)
    now = time.time()
    if cached and now - cached[0] < _REGION_CACHE_TTL:
        return json.loads(cached[1])

    url = (
        f"{MOLIT_BASE}/data/sgg.do" if len(signgu_code) == 2
        else f"{MOLIT_BASE}/data/emd.do" if len(signgu_code) == 5
        else f"{MOLIT_BASE}/data/sido.do"
    )
    body = _molit_request(url, signgu_code)
    data = json.loads(body)
    _region_cache[cache_key] = (now, body)
    return data


def shift_ymd(ymd: str, delta_months: int) -> str:
    year = int(ymd[:4])
    month = int(ymd[4:6])
    idx = year * 12 + (month - 1) + delta_months
    y, m = divmod(idx, 12)
    return f"{y:04d}{m + 1:02d}"


def build_transaction_url(asset_type: str, deal_type: str, lawd_cd: str, deal_ymd: str) -> str:
    return (
        f"{PROXY_BASE}/v1/real-estate/{asset_type}/{deal_type}?"
        + urllib.parse.urlencode({"lawd_cd": lawd_cd, "deal_ymd": deal_ymd})
    )


def summarize(items: list, deal_type: str) -> dict:
    if not items:
        return {"sample_count": 0}
    import statistics as st

    if deal_type == "trade":
        prices = [it["price_10k"] for it in items if isinstance(it.get("price_10k"), (int, float))]
        return {
            "sample_count": len(items),
            "median_price_10k": round(st.median(prices)) if prices else None,
            "min_price_10k": min(prices) if prices else None,
            "max_price_10k": max(prices) if prices else None,
        }
    deposits = [it["deposit_10k"] for it in items if isinstance(it.get("deposit_10k"), (int, float))]
    rents = [it["monthly_rent_10k"] for it in items if isinstance(it.get("monthly_rent_10k"), (int, float))]
    return {
        "sample_count": len(items),
        "median_deposit_10k": round(st.median(deposits)) if deposits else None,
        "min_deposit_10k": min(deposits) if deposits else None,
        "max_deposit_10k": max(deposits) if deposits else None,
        "monthly_rent_avg_10k": round(sum(rents) / len(rents)) if rents else None,
    }


class Handler(BaseHTTPRequestHandler):
    def log_message(self, fmt, *args):
        pass

    def _send_json(self, status: int, payload: dict):
        body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def _fetch_transactions_silent(self, asset_type, deal_type, lawd_cd, deal_ymd):
        """서버 내부용: 성공하면 items 리스트(빈 리스트 포함), 업스트림 호출 자체가
        실패하면 None을 반환한다. None과 "정상 응답인데 거래가 없음"을 구분해야
        "조건에 맞는 단지가 없음"과 "데이터 소스 장애"를 서로 다른 메시지로 보여줄 수 있다."""
        try:
            _status, body = fetch_bytes(
                build_transaction_url(asset_type, deal_type, lawd_cd, deal_ymd),
                headers={"User-Agent": "real-estate-search-local/1.0"},
            )
            data = json.loads(body)
            return data.get("items", [])
        except Exception:
            return None

    def do_GET(self):
        parsed = urllib.parse.urlparse(self.path)
        qs = urllib.parse.parse_qs(parsed.query)

        # ---- 지역 계층 (공식 MOLIT 목록) ----
        if parsed.path == "/api/sido":
            try:
                data = fetch_molit_list("", "sido")
                self._send_json(200, {"results": [{"code": d["signguCode"], "name": d["ctprvnNm"]} for d in data]})
            except Exception as e:
                self._send_json(502, {"error": f"시도 목록 조회 실패: {e}"})
            return

        if parsed.path == "/api/sgg":
            province_code = qs.get("province_code", [""])[0].strip()
            if not (province_code.isdigit() and len(province_code) in (2, 5)):
                self._send_json(400, {"error": "province_code가 올바르지 않습니다."})
                return
            code2 = province_code[:2]
            try:
                data = fetch_molit_list(code2, f"sgg:{code2}")
                self._send_json(200, {"results": [{"code": d["signguCode"], "name": d["signguNm"]} for d in data]})
            except Exception as e:
                self._send_json(502, {"error": f"시군구 목록 조회 실패: {e}"})
            return

        if parsed.path == "/api/emd":
            sgg_code = qs.get("sgg_code", [""])[0].strip()
            if not (sgg_code.isdigit() and len(sgg_code) == 5):
                self._send_json(400, {"error": "sgg_code는 5자리 숫자여야 합니다."})
                return
            try:
                data = fetch_molit_list(sgg_code, f"emd:{sgg_code}")
                self._send_json(200, {"results": [{"code": d["emdCode"], "name": d["emdNm"]} for d in data]})
            except Exception as e:
                self._send_json(502, {"error": f"읍면동 목록 조회 실패: {e}"})
            return

        # ---- 선택한 지역의 아파트/오피스텔 이름 목록 (검색 1단계 결과) ----
        if parsed.path == "/api/complexes":
            asset_type = qs.get("asset_type", [""])[0]
            lawd_cd = qs.get("lawd_cd", [""])[0].strip()
            emd_nm = qs.get("emd_nm", [""])[0].strip()

            if asset_type not in ASSET_TYPES:
                self._send_json(400, {"error": f"asset_type이 올바르지 않습니다: {asset_type}"})
                return
            if not (lawd_cd.isdigit() and len(lawd_cd) == 5):
                self._send_json(400, {"error": "lawd_cd는 5자리 숫자여야 합니다."})
                return

            # 이름 목록은 특정 거래월에 종속되지 않는 정보이므로, 매매+전월세를 함께 훑는다.
            # 거래가 뜸한 단지/동(특히 오피스텔)는 월 1~2개만 봐서는 누락되므로,
            # 최근 N개월을 모두 모아서 그 안에 한 번이라도 등장한 이름은 전부 포함한다.
            target_months = [shift_ymd(current_ymd(), -i) for i in range(COMPLEXES_LOOKBACK_MONTHS)]
            seen: dict[tuple[str, str], bool] = {}
            any_success = False
            with ThreadPoolExecutor(max_workers=12) as pool:
                futures = [
                    pool.submit(self._fetch_transactions_silent, asset_type, deal_type, lawd_cd, ymd)
                    for ymd in target_months
                    for deal_type in DEAL_TYPES
                ]
                for future in as_completed(futures):
                    items = future.result()
                    if items is None:
                        continue
                    any_success = True
                    for it in items:
                        name = it.get("name")
                        district = it.get("district")
                        if not name or (emd_nm and district != emd_nm):
                            continue
                        seen[(name, district)] = True

            if not any_success:
                self._send_json(502, {
                    "error": "실거래가 데이터 소스(k-skill-proxy)에 연결할 수 없습니다. 잠시 후 다시 시도해주세요.",
                })
                return

            results = sorted(
                ({"name": n, "district": d} for (n, d) in seen.keys()),
                key=lambda r: (r["district"] or "", r["name"]),
            )
            self._send_json(200, {
                "results": results,
                "lookback_months": {"from": target_months[-1], "to": target_months[0]},
            })
            return

        # ---- 특정 단지/건물의 최근 N개월 이력 ----
        if parsed.path == "/api/history":
            asset_type = qs.get("asset_type", [""])[0]
            deal_type = qs.get("deal_type", [""])[0]
            lawd_cd = qs.get("lawd_cd", [""])[0].strip()
            end_ymd = qs.get("end_ymd", [""])[0].strip()
            name = qs.get("name", [""])[0]
            district = qs.get("district", [""])[0]
            months_raw = qs.get("months", ["12"])[0].strip()

            err = self._validate_query(asset_type, deal_type, lawd_cd, end_ymd)
            if err:
                self._send_json(400, {"error": err})
                return
            if not name:
                self._send_json(400, {"error": "name(단지/건물명)이 필요합니다."})
                return
            if not (months_raw.isdigit() and int(months_raw) in HISTORY_MONTHS_CHOICES):
                self._send_json(400, {"error": f"months는 {sorted(HISTORY_MONTHS_CHOICES)} 중 하나여야 합니다."})
                return
            months = int(months_raw)

            target_months = [shift_ymd(end_ymd, -i) for i in range(months)]
            month_items: dict[str, list] = {}
            any_success = False
            with ThreadPoolExecutor(max_workers=12) as pool:
                future_map = {
                    pool.submit(self._fetch_transactions_silent, asset_type, deal_type, lawd_cd, ymd): ymd
                    for ymd in target_months
                }
                for future in as_completed(future_map):
                    ymd = future_map[future]
                    items = future.result()
                    if items is None:
                        continue
                    any_success = True
                    matched = [it for it in items if it.get("name") == name and (not district or it.get("district") == district)]
                    month_items[ymd] = matched

            if not any_success:
                self._send_json(502, {
                    "error": "실거래가 데이터 소스(k-skill-proxy)에 연결할 수 없습니다. 잠시 후 다시 시도해주세요.",
                })
                return

            all_items = []
            monthly_counts = []
            for ymd in sorted(target_months):
                matched = month_items.get(ymd, [])
                monthly_counts.append({"deal_ymd": ymd, "count": len(matched)})
                all_items.extend(matched)
            all_items.sort(key=lambda it: it.get("deal_date") or "", reverse=True)

            self._send_json(200, {
                "name": name,
                "district": district or None,
                "months": months,
                "items": all_items,
                "summary": summarize(all_items, deal_type),
                "monthly_counts": monthly_counts,
                "range": {"from": target_months[-1], "to": target_months[0]},
            })
            return

        # ---- 정적 파일 ----
        rel_path = parsed.path.lstrip("/") or "index.html"
        file_path = (STATIC_DIR / rel_path).resolve()
        if STATIC_DIR.resolve() not in file_path.parents and file_path != STATIC_DIR.resolve():
            self.send_response(403)
            self.end_headers()
            return
        if file_path.is_file():
            content_type = "text/html; charset=utf-8" if file_path.suffix == ".html" else "application/octet-stream"
            body = file_path.read_bytes()
            self.send_response(200)
            self.send_header("Content-Type", content_type)
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)
        else:
            self.send_response(404)
            self.end_headers()

    def _validate_query(self, asset_type, deal_type, lawd_cd, deal_ymd):
        if asset_type not in ASSET_TYPES:
            return f"asset_type이 올바르지 않습니다: {asset_type}"
        if deal_type not in DEAL_TYPES:
            return f"deal_type이 올바르지 않습니다: {deal_type}"
        if not (lawd_cd.isdigit() and len(lawd_cd) == 5):
            return "lawd_cd는 5자리 숫자여야 합니다."
        if not (deal_ymd.isdigit() and len(deal_ymd) == 6):
            return "deal_ymd는 6자리 YYYYMM 형식이어야 합니다."
        return None


if __name__ == "__main__":
    server = ThreadingHTTPServer((HOST, PORT), Handler)
    print(f"부동산 실거래가 조회 앱 실행 중: http://{HOST}:{PORT} (로컬에서는 http://localhost:{PORT})")
    print("종료하려면 Ctrl+C")
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
