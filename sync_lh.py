"""Fetch LH public housing notices using the approved data.go.kr service.
Only publication dates are shown as publication events: application periods require a separate verified source.
Never store the API key in the repository.
"""
import datetime as dt
import hashlib
from html import unescape
import json
import os
import re
import time
import urllib.error
from pathlib import Path
import urllib.parse
import urllib.request

URL = "https://apis.data.go.kr/B552555/lhLeaseNoticeInfo1/lhLeaseNoticeInfo1"
KEY = os.environ.get("LH_API_KEY", "").strip()
if not KEY:
    raise SystemExit("LH_API_KEY GitHub Actions secret is missing")
TODAY = dt.date.today()
START = TODAY - dt.timedelta(days=365)
END = TODAY + dt.timedelta(days=60)

def normalize_date(value):
    if not value:
        return ""
    value = str(value).strip().replace(".", "-").replace("/", "-")
    if len(value) >= 10:
        value = value[:10]
    elif len(value) == 8 and value.isdigit():
        value = value[:4] + "-" + value[4:6] + "-" + value[6:]
    try:
        return dt.date.fromisoformat(value).isoformat()
    except ValueError:
        return ""

def rows_from(data):
    """Walk LH's nested dsSch/dsList response without mistaking wrappers for notices."""
    found = []
    def visit(value):
        if isinstance(value, list):
            for item in value:
                visit(item)
        elif isinstance(value, dict):
            keys = {str(k).upper() for k in value}
            if "PAN_NM" in keys or "PAN_ID" in keys:
                found.append(value)
            else:
                for item in value.values():
                    if isinstance(item, (list, dict)):
                        visit(item)
    visit(data)
    return found

def get_page(category, page):
    params = {
        "ServiceKey": KEY,
        "PG_SZ": "100",
        "PAGE": str(page),
        "UPP_AIS_TP_CD": category,
        "PAN_NT_ST_DT": START.strftime("%Y.%m.%d"),
        "CLSG_DT": END.strftime("%Y.%m.%d"),
    }
    req = urllib.request.Request(URL + "?" + urllib.parse.urlencode(params),
                                 headers={"User-Agent": "HousingCalendar/1.1"})
    for attempt, delay in enumerate((5, 15, None), start=1):
        try:
            with urllib.request.urlopen(req, timeout=35) as resp:
                raw = resp.read()
            break
        except (TimeoutError, urllib.error.URLError) as exc:
            reason = exc.reason if isinstance(exc, urllib.error.URLError) else exc
            if not isinstance(reason, TimeoutError):
                raise
            if delay is None:
                raise RuntimeError(
                    f"LH API timed out after {attempt} attempts (category={category}, page={page})"
                ) from exc
            print(f"LH API timeout (category={category}, page={page}); retrying in {delay}s", flush=True)
            time.sleep(delay)
    try:
        data = json.loads(raw)
    except ValueError as exc:
        raise RuntimeError("LH API did not return JSON: " + raw[:160].decode("utf-8", "replace")) from exc
    if isinstance(data, dict):
        if str(data.get("SS_CODE", "Y")).upper() not in ("Y", "00", "SUCCESS"):
            raise RuntimeError("LH API returned an error: " + str(data)[:250])
        for key in ("resHeader", "header"):
            header = data.get(key)
            if isinstance(header, dict) and str(header.get("SS_CODE", "Y")).upper() not in ("Y", "00", "SUCCESS"):
                raise RuntimeError("LH API returned an error: " + str(header)[:250])
    rows = rows_from(data)
    if page == 1:
        print(f"LH category={category}: rows={len(rows)}; top-level keys={list(data)[:12] if isinstance(data, dict) else type(data).__name__}; sample fields={list(rows[0])[:25] if rows else []}; dsSch shape={[(list(v)[:12] if isinstance(v,dict) else type(v).__name__) for v in data.get('dsSch',[])[:2]] if isinstance(data,dict) and isinstance(data.get('dsSch'),list) else 'n/a'}")
    return rows

def infer_targets(title, kind="", broad=""):
    """Keyword-based discovery tags, not an eligibility determination."""
    text = " ".join((title, kind, broad))
    targets = []
    if any(word in text for word in ("신혼", "신생아", "예비신혼")):
        targets.append("신혼부부")
    if any(word in text for word in ("청년", "대학생", "사회초년생")):
        targets.append("청년")
    if any(word in text for word in ("일반", "국민임대", "통합공공임대", "공공분양", "10년공공임대", "10년 분양전환", "영구임대")):
        targets.append("일반공급")
    if "생애최초" in text:
        targets.append("생애최초")
    return targets

# Verified application periods from published LH notice details.
# These overrides are temporary until application dates are parsed automatically.
VERIFIED_APPLICATION_DATES = {
    "2015122300020958": ("2026-11-10", "2026-11-12"),
    "2015122300020936": ("2026-11-10", "2026-11-12"),
    "2015122300020960": ("2026-11-10", "2026-11-12"),
}

# Only accept explicit application-period fields, never announcement or closing dates.
# Some LH API versions omit these fields; those notices stay publication-only.
APPLICATION_DATE_PAIRS = (
    ("RCEPT_ST_DT", "RCEPT_ED_DT"),
    ("RCEPT_BGN_DT", "RCEPT_END_DT"),
    ("RCEPT_BGNG_DT", "RCEPT_END_DT"),
    ("APLY_ST_DT", "APLY_ED_DT"),
    ("APLY_BGNG_DT", "APLY_END_DT"),
    ("SBSC_ST_DT", "SBSC_ED_DT"),
    ("SBSCRB_ST_DT", "SBSCRB_ED_DT"),
    ("RCPT_ST_DT", "RCPT_ED_DT"),
    ("RECRUIT_ST_DT", "RECRUIT_END_DT"),
)

def extract_application_period(row):
    fields = {str(k).upper(): v for k, v in row.items()}
    for start_key, end_key in APPLICATION_DATE_PAIRS:
        start = normalize_date(fields.get(start_key))
        end = normalize_date(fields.get(end_key))
        if start and end and start <= end:
            return (start, end), f"LH API {start_key}/{end_key}"
    return None, ""


def supply_application_period(html):
    periods = set()
    sections = re.finditer(
        r"<h[2-6]\b[^>]*>(.*?)</h[2-6]\s*>(.*?)(?=<h[2-6]\b|\Z)",
        html, re.DOTALL | re.IGNORECASE,
    )
    for section in sections:
        heading = re.sub(r"<[^>]+>", "", section[1]).strip()
        if not heading.startswith("공급일정"):
            continue
        for item in re.findall(r"<li\b[^>]*>(.*?)</li\s*>", section[2], re.DOTALL | re.IGNORECASE):
            label = unescape(re.sub(r"<[^>]+>", "", item)).strip()
            match = re.match(r"접수\s*기간\s*[:：]\s*(\d{4}[.\-/]\d{2}[.\-/]\d{2})\s*[~∼～]\s*(\d{4}[.\-/]\d{2}[.\-/]\d{2})", label)
            if match:
                start, end = map(normalize_date, match.groups())
                if start and end and start <= end:
                    periods.add((start, end))
    return next(iter(periods)) if len(periods) == 1 else None


def detail_application_period(link):
    """Read only LH's explicit application-period variables."""
    parsed = urllib.parse.urlsplit(link)
    if parsed.hostname != "apply.lh.or.kr" or not parsed.path.endswith("/selectWrtancInfo.do"):
        return None, ""
    request = urllib.request.Request(link, headers={"User-Agent": "HousingCalendar/1.1"})
    for attempt in range(3):
        try:
            with urllib.request.urlopen(request, timeout=25) as response:
                html = response.read().decode("utf-8")
            break
        except (OSError, UnicodeError):
            if attempt == 2:
                print("WARNING: LH detail dates unavailable:", parsed.query)
                return None, ""
            time.sleep(2)
    period = supply_application_period(html)
    if period:
        return period, "LH 공식 공급일정 접수기간"
    start_match = re.search(r"var\s+sbscAcpStDt\s*=\s*['\"]([0-9.\-/]+)['\"]", html)
    end_match = re.search(r"var\s+sbscAcpClsgDt\s*=\s*['\"]([0-9.\-/]+)['\"]", html)
    start = normalize_date(start_match.group(1)) if start_match else ""
    end = normalize_date(end_match.group(1)) if end_match else ""
    if start and end and start <= end:
        return (start, end), "LH official detail application period"
    return None, ""

def make_notice(row):
    title = str(row.get("PAN_NM") or "").strip()
    area = str(row.get("CNP_CD_NM") or "").strip()
    if not title:
        return None
    if "서울" in area or area == "11":
        region = "서울"
    elif "경기" in area or area == "41":
        region = "경기"
    elif "인천" in area or area == "28":
        region = "인천"
    elif area in ("전국", "전체", ""):
        region = "서울" if "서울" in title else "경기" if "경기" in title else "인천" if "인천" in title else None
    else:
        return None
    if not region:
        return None
    kind = str(row.get("AIS_TP_CD_NM") or "").strip()
    broad = str(row.get("UPP_AIS_TP_NM") or "").strip()
    combined = title + " " + kind + " " + broad
    if any(k in combined for k in ("상가", "토지", "주차장", "어린이집 운영", "어린이집운영")):
        return None
    if any(k in combined for k in ("분양", "신혼희망타운")) and not any(k in combined for k in ("임대", "전세", "행복주택")):
        typ = "공공분양"
    else:
        typ = "공공임대"
    posted = normalize_date(row.get("PAN_NT_ST_DT") or row.get("PAN_NT_DT") or row.get("PAN_DT"))
    if not posted:
        return None
    link = str(row.get("DTL_URL") or "").strip()
    if not link.startswith(("https://", "http://")):
        link = "https://apply.lh.or.kr/lhapply/apply/wt/wrtanc/selectWrtancList.do?mi=1026"
    stable = str(row.get("PAN_ID") or row.get("PAN_NO") or link + title)
    uid = hashlib.sha256(stable.encode()).hexdigest()[:18]
    application, date_source = extract_application_period(row)
    if not application:
        application = VERIFIED_APPLICATION_DATES.get(str(row.get("PAN_ID") or ""))
        if application:
            date_source = "verified override"
    if not application:
        application, date_source = detail_application_period(link)
    return {
        "id": "LH-" + uid,
        "title": title,
        "agency": "LH",
        "region": region,
        "type": typ,
        "targets": infer_targets(title, kind, broad),
        "start": application[0] if application else posted,
        "end": application[1] if application else posted,
        "eventKind": "application" if application else "publication",
        "dateSource": date_source if application else "LH announcement date",
        "detailUrl": link,
        "memo": (f"청약 접수기간 {application[0]}~{application[1]} ({date_source}). 접수 시간과 신청 자격은 LH 공식 공고문에서 확인하세요." if application else "LH 공식 공고 게시일입니다. 청약 접수 시작·마감일이 아닙니다. 접수 일정과 신청자격은 반드시 공식 공고문에서 확인하세요. 세부유형: " + (kind or "미확인")),
        "isSample": False,
    }

def main():
    notices = {}
    counts = {"raw": 0, "usable": 0, "application": 0, "publication": 0}
    previous_path = Path(__file__).with_name("lh_notices.json")
    previous = {}
    if previous_path.exists():
        try:
            previous = {n["id"]: n for n in json.loads(previous_path.read_text(encoding="utf-8")).get("entries", [])
                        if isinstance(n, dict) and n.get("id") and n.get("eventKind") == "application"}
        except (OSError, ValueError, KeyError, TypeError) as exc:
            print("WARNING: prior LH dates unavailable:", exc)
    for category in ("06", "13", "05", "39"):
        for page in range(1, 51):
            chunk = get_page(category, page)
            counts["raw"] += len(chunk)
            for row in chunk:
                notice = make_notice(row)
                if notice:
                    old = previous.get(notice["id"])
                    if old and notice["eventKind"] != "application":
                        # Do not regress an already verified application event to its publication date.
                        if normalize_date(old.get("start")) and normalize_date(old.get("end")):
                            notice.update(start=old["start"], end=old["end"], eventKind="application",
                                          dateSource=old.get("dateSource", "previous verified record"),
                                          memo=old.get("memo", notice["memo"]))
                    notices[notice["id"]] = notice
                    counts["usable"] += 1
                    counts[notice["eventKind"]] += 1
            if len(chunk) < 100:
                break
    print(f"LH diagnostic: {counts}")
    if not notices:
        print("WARNING: LH returned no usable Seoul/Gyeonggi notices. Existing LH data preserved.")
        return
    for uid, old in previous.items():
        if uid not in notices and old.get("end", "") >= TODAY.isoformat():
            notices[uid] = old
    output = Path(__file__).with_name("lh_notices.json")
    output.write_text(json.dumps({"entries": sorted(notices.values(), key=lambda n: n["start"])}, ensure_ascii=False, indent=2), encoding="utf-8")
    print(f"LH public notices: {len(notices)} entries; application={counts['application']}, publication={counts['publication']}")

if __name__ == "__main__":
    main()
