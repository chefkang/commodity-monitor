from __future__ import annotations

import argparse
import csv
import email.utils
import json
import math
import os
import re
import shutil
import socket
import subprocess
import sys
import tempfile
import time
import xml.etree.ElementTree as ET
from collections import Counter, defaultdict
from dataclasses import dataclass
from datetime import date, datetime, timedelta
from pathlib import Path
from typing import Any
from urllib.parse import quote_plus
from zoneinfo import ZoneInfo

import pandas as pd
import requests
from bs4 import BeautifulSoup

from foshan_aluminum import collect_foshan_rows
import market_quality as quality


ROOT = Path(__file__).resolve().parents[1]
CONFIG_PATH = ROOT / "config" / "materials.json"
DATA_DIR = ROOT / "data"
DASHBOARD_DIR = ROOT / "dashboard"
BRIEFS_DIR = ROOT / "briefs"
OUTPUTS_DIR = ROOT / "outputs"
RUNTIME_DIR = ROOT / "runtime"
PRICE_CSV = DATA_DIR / "prices.csv"
LATEST_JSON = DATA_DIR / "latest.json"
NEWS_JSON = DATA_DIR / "news.json"
DASHBOARD_DATA = DASHBOARD_DIR / "data.js"
MANUAL_PRICE_CSV = DATA_DIR / "manual_prices.csv"
FOSHAN_REFERENCE_CSV = DATA_DIR / "public_references" / "foshan_aluminum.csv"
TIMEZONE = ZoneInfo("Asia/Shanghai")
AKSHARE_TIMEOUT_SECONDS = int(os.environ.get("COMMODITY_MONITOR_AKSHARE_TIMEOUT_SECONDS", "240"))
REFRESH_LOCK_DIR = RUNTIME_DIR / "locks" / "commodity-monitor-refresh.lock"
BASIS_NAMES = {
    "CU": "铜", "AL": "铝", "SN": "锡", "LC": "碳酸锂", "PP": "聚丙烯",
    "V": "聚氯乙烯", "L": "聚乙烯", "SI": "工业硅", "RU": "天然橡胶",
    "SP": "纸浆", "FG": "玻璃", "EB": "苯乙烯", "NI": "镍", "ZN": "锌",
    "HC": "热轧卷板", "I": "铁矿石", "AG": "白银",
}


UP_KEYWORDS = [
    "上涨",
    "涨价",
    "上调",
    "反弹",
    "走强",
    "供应紧张",
    "短缺",
    "减产",
    "停产",
    "检修",
    "罢工",
    "制裁",
    "关税",
    "冲突",
    "中东",
    "红海",
    "库存下降",
    "出口限制",
    "surge",
    "rally",
    "rise",
    "higher",
    "shortage",
    "tight supply",
    "strike",
    "sanction",
    "tariff",
    "disruption",
    "conflict",
    "export ban",
]

DOWN_KEYWORDS = [
    "下跌",
    "走弱",
    "下调",
    "回落",
    "降价",
    "需求疲软",
    "库存增加",
    "过剩",
    "复产",
    "slump",
    "fall",
    "lower",
    "weak demand",
    "surplus",
    "oversupply",
]

NEWS_EXCLUDE_KEYWORDS = [
    "黑马",
    "股票",
    "股价",
    "涨停",
    "概念股",
    "财富号",
    "问询函",
    "可转换公司债券",
    "公告",
    "研报",
    "目标价",
]


@dataclass
class PriceRecord:
    date: str
    material_id: str
    material_name: str
    category: str
    price: float
    unit: str
    source: str
    provider: str
    symbol: str = ""
    source_date: str = ""
    daily_change_pct: float | None = None
    near_contract_price: float | None = None
    dominant_contract_price: float | None = None
    dom_basis_rate: float | None = None
    notes: str = ""
    price_low: float | None = None
    price_high: float | None = None
    change_amount: float | None = None
    tax_basis: str = ""
    source_url: str = ""
    observed_at: str = ""

    def to_dict(self) -> dict[str, Any]:
        return {
            "date": self.date,
            "material_id": self.material_id,
            "material_name": self.material_name,
            "category": self.category,
            "price": self.price,
            "unit": self.unit,
            "source": self.source,
            "provider": self.provider,
            "symbol": self.symbol,
            "source_date": self.source_date or self.date,
            "daily_change_pct": self.daily_change_pct,
            "near_contract_price": self.near_contract_price,
            "dominant_contract_price": self.dominant_contract_price,
            "dom_basis_rate": self.dom_basis_rate,
            "notes": self.notes,
            "price_low": self.price_low,
            "price_high": self.price_high,
            "change_amount": self.change_amount,
            "tax_basis": self.tax_basis,
            "source_url": self.source_url,
            "observed_at": self.observed_at,
        }


def load_config(path: Path = CONFIG_PATH) -> dict[str, Any]:
    with path.open("r", encoding="utf-8") as f:
        return json.load(f)


def ensure_dirs() -> None:
    for path in [DATA_DIR, DASHBOARD_DIR, BRIEFS_DIR, OUTPUTS_DIR, RUNTIME_DIR]:
        path.mkdir(parents=True, exist_ok=True)


def log_status(message: str, *, stream: Any = sys.stdout) -> None:
    print(message, file=stream, flush=True)


def now_cn() -> datetime:
    return datetime.now(TIMEZONE)


def acquire_refresh_lock(timeout_seconds: int = 480, stale_seconds: int = 7200, poll_seconds: int = 2) -> Path:
    REFRESH_LOCK_DIR.parent.mkdir(parents=True, exist_ok=True)
    started_wait = time.monotonic()
    warned_waiting = False

    while True:
        try:
            REFRESH_LOCK_DIR.mkdir()
            owner = {
                "pid": os.getpid(),
                "host": socket.gethostname(),
                "started_at": now_cn().isoformat(),
            }
            (REFRESH_LOCK_DIR / "owner.json").write_text(json.dumps(owner, ensure_ascii=False, indent=2), encoding="utf-8")
            return REFRESH_LOCK_DIR
        except FileExistsError:
            owner_started = None
            owner_path = REFRESH_LOCK_DIR / "owner.json"
            if owner_path.exists():
                try:
                    owner = json.loads(owner_path.read_text(encoding="utf-8"))
                    owner_started_text = owner.get("started_at")
                    if owner_started_text:
                        owner_started = datetime.fromisoformat(str(owner_started_text))
                except Exception:
                    owner_started = None

            if owner_started is not None:
                age_seconds = (now_cn() - owner_started).total_seconds()
                if age_seconds >= stale_seconds:
                    shutil.rmtree(REFRESH_LOCK_DIR, ignore_errors=True)
                    continue

            waited_seconds = time.monotonic() - started_wait
            if waited_seconds >= timeout_seconds:
                raise RuntimeError(f"Another commodity refresh is still holding the lock after {timeout_seconds}s.")

            if not warned_waiting:
                log_status("Another commodity refresh is already running; waiting for the lock...")
                warned_waiting = True
            time.sleep(poll_seconds)


def release_refresh_lock(lock_dir: Path | None) -> None:
    if not lock_dir:
        return
    shutil.rmtree(lock_dir, ignore_errors=True)


def clamp(value: float, low: float, high: float) -> float:
    return max(low, min(high, value))


def clean_float(value: Any) -> float | None:
    if value is None:
        return None
    try:
        if pd.isna(value):
            return None
    except TypeError:
        pass
    text = str(value).replace(",", "").replace("%", "").strip()
    if text in {"", "-", "nan", "None"}:
        return None
    try:
        number = float(text)
        return number if math.isfinite(number) else None
    except ValueError:
        return None


def clean_text(value: Any, fallback: str = "") -> str:
    """CSV columns added later are NaN for old rows, never JSON NaN strings."""
    if value is None:
        return fallback
    try:
        if pd.isna(value):
            return fallback
    except (TypeError, ValueError):
        pass
    text = str(value).strip()
    return text if text else fallback


def reference_fields(row: Any, material: dict[str, Any] | None = None) -> dict[str, Any]:
    material = material or {}
    return {
        "price_low": clean_float(row.get("price_low")),
        "price_high": clean_float(row.get("price_high")),
        "change_amount": clean_float(row.get("change_amount")),
        "tax_basis": clean_text(row.get("tax_basis"), material.get("tax_basis", "")),
        "source_url": clean_text(row.get("source_url"), material.get("source_url", "")),
        "observed_at": clean_text(row.get("observed_at")),
    }


def parse_yyyymmdd(value: Any) -> str:
    text = str(value).strip()
    if re.fullmatch(r"\d{8}", text):
        return datetime.strptime(text, "%Y%m%d").date().isoformat()
    if re.fullmatch(r"\d{4}-\d{2}-\d{2}", text):
        return text
    raise ValueError(f"Cannot parse date: {value!r}")


def infer_mmdd(mmdd: str, today: date) -> str:
    month, day = [int(part) for part in mmdd.split("-")]
    guessed = date(today.year, month, day)
    if guessed > today + timedelta(days=7):
        guessed = date(today.year - 1, month, day)
    return guessed.isoformat()


def filter_requested_basis_table(table: pd.DataFrame, symbols: list[str]) -> pd.DataFrame:
    """Isolate requested rows before AKShare encounters new, unmapped commodities."""
    if not {0, 1, 2, 3, 5, 6}.issubset(table.columns):
        raise ValueError("Unrecognized Sunsirs basis table columns")
    unknown = sorted(set(symbols) - set(BASIS_NAMES))
    if unknown:
        raise ValueError(f"No verified basis name mapping for {unknown}")
    names = {BASIS_NAMES[symbol] for symbol in symbols}
    return table.loc[table[0].astype(str).str.replace(r"\s+", "", regex=True).isin(names)].copy()


def published_basis_end(end: date) -> date:
    """The daily spot/futures comparison is published at 16:30 Beijing time."""
    current = now_cn()
    result = min(end, current.date())
    if result == current.date() and (current.hour, current.minute) < (16, 30):
        result -= timedelta(days=1)
    while result.weekday() >= 5:
        result -= timedelta(days=1)
    return result


def fetch_akshare_rows(start: date, end: date, symbols: list[str]) -> list[dict[str, Any]]:
    helper = """
import json
import sys
import warnings
from pathlib import Path

import akshare as ak
import akshare.futures.futures_basis as basis

sys.path.insert(0, sys.argv[5])
from commodity_monitor import filter_requested_basis_table

output_path = Path(sys.argv[1])
start_day = sys.argv[2]
end_day = sys.argv[3]
symbols = json.loads(sys.argv[4])
original_check = basis._check_information
basis._check_information = lambda table, day: original_check(filter_requested_basis_table(table, symbols), day)

with warnings.catch_warnings():
    warnings.simplefilter("ignore")
    df = ak.futures_spot_price_daily(
        start_day=start_day,
        end_day=end_day,
        vars_list=symbols,
    )

output_path.write_text(df.to_json(orient="records", force_ascii=False), encoding="utf-8")
"""
    with tempfile.TemporaryDirectory(prefix="commodity-monitor-akshare-") as tmp_dir:
        output_path = Path(tmp_dir) / "akshare.json"
        try:
            completed = subprocess.run(
                [
                    sys.executable,
                    "-c",
                    helper,
                    str(output_path),
                    start.strftime("%Y%m%d"),
                    end.strftime("%Y%m%d"),
                    json.dumps(symbols, ensure_ascii=False),
                    str(Path(__file__).resolve().parent),
                ],
                capture_output=True,
                check=True,
                encoding="utf-8",
                errors="replace",
                text=True,
                timeout=AKSHARE_TIMEOUT_SECONDS,
            )
        except subprocess.TimeoutExpired as exc:
            raise RuntimeError(f"AKShare request timed out after {AKSHARE_TIMEOUT_SECONDS}s") from exc
        except subprocess.CalledProcessError as exc:
            detail = (exc.stderr or exc.stdout or "").strip()
            message = detail.splitlines()[-1] if detail else f"exit code {exc.returncode}"
            raise RuntimeError(f"AKShare request failed: {message}") from exc

        if not output_path.exists():
            detail = (completed.stderr or completed.stdout or "").strip()
            raise RuntimeError(f"AKShare request finished without output: {detail or 'no details'}")

        raw = output_path.read_text(encoding="utf-8").strip()
    if not raw:
        return []
    try:
        return json.loads(raw)
    except json.JSONDecodeError as exc:
        snippet = raw[:300]
        raise RuntimeError(f"AKShare returned invalid JSON: {snippet}") from exc


def fetch_akshare_records(
    config: dict[str, Any], start: date, end: date, refresh_warnings: list[str] | None = None
) -> list[PriceRecord]:
    materials = {
        item["symbol"]: item
        for item in config["materials"]
        if item.get("provider") == "akshare_basis" and item.get("symbol")
    }
    if not materials:
        return []

    symbols = list(materials.keys())
    records: list[PriceRecord] = []
    basis_end = published_basis_end(end)
    rows: list[dict[str, Any]] = []
    if start <= basis_end:
        try:
            rows = fetch_akshare_rows(start, basis_end, symbols)
        except Exception as exc:
            add_price_warning(refresh_warnings, f"AKShare现期表抓取异常，尝试同口径直连补充：{type(exc).__name__}: {exc}")

    for row in rows:
        symbol = str(row.get("symbol", "")).strip()
        material = materials.get(symbol)
        if not material:
            continue
        price = clean_float(row.get("spot_price"))
        if price is None:
            continue
        near = clean_float(row.get("near_contract_price"))
        dominant = clean_float(row.get("dominant_contract_price"))
        basis_rate = clean_float(row.get("dom_basis_rate"))
        source_date = parse_yyyymmdd(row.get("date"))
        records.append(
            PriceRecord(
                date=source_date,
                material_id=material["id"],
                material_name=material["name"],
                category=material["category"],
                price=price,
                unit=material.get("unit", "元/吨"),
                source=material.get("source_name", "AKShare"),
                provider="akshare_basis",
                symbol=symbol,
                source_date=source_date,
                near_contract_price=near,
                dominant_contract_price=dominant,
                dom_basis_rate=basis_rate,
            )
        )
    # Keep backfill bounded; the existing verified history is retained by the merger.
    recent_start = max(start, basis_end - timedelta(days=6))
    present = {(record.date, record.symbol) for record in records}
    session = requests.Session()
    day = recent_start
    while day <= basis_end:
        missing = {symbol: material for symbol, material in materials.items() if (day.isoformat(), symbol) not in present}
        if day.weekday() < 5 and missing:
            try:
                html = get_with_100ppi_check(session, f"https://www.100ppi.com/sf/day-{day.isoformat()}.html")
                records.extend(parse_sunsirs_basis_records(html, day, missing, refresh_warnings))
            except Exception as exc:
                names = "、".join(material["name"] for material in missing.values())
                add_price_warning(refresh_warnings, f"生意社现期表 {day.isoformat()}（{names}）未取得有效补充，沿用已有历史：{type(exc).__name__}: {exc}")
        day += timedelta(days=1)
    return records


def add_price_warning(warnings: list[str] | None, message: str) -> None:
    if warnings is not None and message not in warnings:
        warnings.append(message)
    log_status(message, stream=sys.stderr)


def parse_sunsirs_basis_records(
    html: str, target_date: date, materials: dict[str, dict[str, Any]],
    refresh_warnings: list[str] | None = None,
) -> list[PriceRecord]:
    """Parse only verified requested spot columns, ignoring unrelated new products."""
    soup = BeautifulSoup(html, "lxml")
    stamp = soup.select_one(".title2")
    match = re.search(r"(\d{4})年(\d{1,2})月(\d{1,2})日", stamp.get_text() if stamp else "")
    if not match or date(*(int(part) for part in match.groups())) != target_date:
        raise ValueError(f"Basis table publication date does not match {target_date.isoformat()}")
    table = soup.find("table", id="fdata")
    rows = [row for row in table.find_all("tr") if row.find_parent("table") is table] if table else []
    headers = [[re.sub(r"\s+", "", cell.get_text()) for cell in row.find_all(["td", "th"], recursive=False)] for row in rows[:2]]
    if headers != [["商品", "现货", "最近合约", "主力合约"], ["价格", "代码", "价格", "现期差1", "代码", "价格", "现期差2"]]:
        raise ValueError("Unrecognized Sunsirs spot/futures table headers")
    text = re.sub(r"\s+", "", soup.get_text())
    if not re.search(r"单位[:：]元/吨", text):
        raise ValueError("Missing verified basis table unit 元/吨")
    by_name = {BASIS_NAMES[symbol]: (symbol, material) for symbol, material in materials.items() if symbol in BASIS_NAMES}
    records: list[PriceRecord] = []
    seen: set[str] = set()
    for row in rows[2:]:
        cells = row.find_all(["td", "th"], recursive=False)
        name = re.sub(r"\s+", "", cells[0].get_text()) if cells else ""
        if name not in by_name:
            continue
        symbol, material = by_name[name]
        seen.add(symbol)
        try:
            if len(cells) != 8:
                raise ValueError("Unexpected spot/futures column count")
            price = clean_float(cells[1].get_text())
            if price is None or price <= 0:
                raise ValueError("No valid spot price")
            unit = material.get("unit", "元/吨")
            notes = ""
            if symbol == "AG":
                if unit != "元/千克" or "白银为元/千克" not in text:
                    raise ValueError("Silver unit not verified as 元/千克")
            elif symbol == "FG":
                if unit != "元/吨" or "玻璃现货为元/平方米" not in text:
                    raise ValueError("Glass source unit not verified as 元/平方米")
                price *= 80
                notes = "生意社玻璃现货元/平方米按既有AKShare口径×80折算为元/吨；并非电子级玻纤布直接报价。"
            elif unit != "元/吨":
                raise ValueError(f"Unverified configured spot unit: {unit}")
            near = clean_float(cells[3].get_text())
            dominant = clean_float(cells[6].get_text())
            records.append(PriceRecord(
                date=target_date.isoformat(), material_id=material["id"], material_name=material["name"],
                category=material["category"], price=price, unit=unit,
                source="生意社现货与期货（同口径直连补充）", provider="akshare_basis", symbol=symbol,
                source_date=target_date.isoformat(), near_contract_price=near,
                dominant_contract_price=dominant,
                dom_basis_rate=(dominant - price) / price if dominant is not None else None, notes=notes,
            ))
        except Exception as exc:
            add_price_warning(refresh_warnings, f"生意社现期表 {target_date.isoformat()} {material['name']}数据校验失败，沿用已有历史：{exc}")
    for symbol, material in materials.items():
        if symbol not in seen:
            add_price_warning(refresh_warnings, f"生意社现期表 {target_date.isoformat()} 缺少目标品种 {material['name']}，沿用已有历史。")
    return records


def get_with_100ppi_check(session: requests.Session, url: str, max_attempts: int = 2) -> str:
    headers = {
        "User-Agent": (
            "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
            "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/125 Safari/537.36"
        )
    }
    for attempt in range(max_attempts):
        try:
            response = session.get(url, headers=headers, timeout=25)
            response.raise_for_status()
            text = response.text
            if "HW_CHECK" in text:
                match = re.search(r'var\s+_0x2\s*=\s*"([^"]+)"', text)
                if match:
                    domain = re.sub(r"^https?://([^/]+).*$", r"\1", url)
                    session.cookies.set("HW_CHECK", match.group(1), domain=domain, path="/")
                    response = session.get(url, headers=headers, timeout=25)
                    response.raise_for_status()
                    text = response.text
            if not text.strip():
                raise ValueError("Empty HTTP response body")
            if "HW_CHECK" in text and not BeautifulSoup(text, "lxml").find("table"):
                raise ValueError("Sunsirs cookie check did not return a data page")
            return text
        except (requests.RequestException, ValueError):
            if attempt + 1 >= max_attempts:
                raise
            time.sleep(attempt + 1)
    raise ValueError("No Sunsirs request attempts configured")


def fetch_sunsirs_vane_records(
    config: dict[str, Any], today: date, refresh_warnings: list[str] | None = None
) -> list[PriceRecord]:
    records: list[PriceRecord] = []
    session = requests.Session()
    for material in config["materials"]:
        url = material.get("url") if material.get("provider") == "sunsirs_vane" else material.get("sunsirs_url")
        if not url:
            continue
        source_name = (
            material.get("source_name", "生意社基准价")
            if material.get("provider") == "sunsirs_vane"
            else material.get("sunsirs_source_name", "生意社基准价")
        )
        try:
            html = get_with_100ppi_check(session, url)
            soup = BeautifulSoup(html, "lxml")
            lines = [line.strip() for line in soup.get_text("\n").splitlines() if line.strip()]
        except Exception as exc:
            add_price_warning(refresh_warnings, f"生意社 {material['name']}（{material['id']}）抓取失败，沿用已有历史：{type(exc).__name__}: {exc}")
            continue

        table_start = None
        for idx, line in enumerate(lines):
            if line == "日期" and idx + 2 < len(lines) and lines[idx + 1] == "价格":
                table_start = idx + 3
                break
        if table_start is None:
            add_price_warning(refresh_warnings, f"生意社 {material['name']}（{material['id']}）未找到价格表，沿用已有历史。")
            continue

        before_count = len(records)
        pos = table_start
        while pos + 2 < len(lines):
            raw_date, raw_price, raw_change = lines[pos], lines[pos + 1], lines[pos + 2]
            if not re.fullmatch(r"\d{2}-\d{2}", raw_date):
                break
            price = clean_float(raw_price)
            if price is not None and price > 0:
                try:
                    record_date = infer_mmdd(raw_date, today)
                    if date.fromisoformat(record_date) > today:
                        raise ValueError(f"Future source date: {record_date}")
                except ValueError as exc:
                    add_price_warning(refresh_warnings, f"生意社 {material['name']}（{material['id']}）忽略无效行情日期 {raw_date}：{exc}")
                    pos += 3
                    continue
                records.append(
                    PriceRecord(
                        date=record_date,
                        material_id=material["id"],
                        material_name=material["name"],
                        category=material["category"],
                        price=price,
                        unit=material.get("unit", "元/吨"),
                        source=source_name,
                        provider="sunsirs_vane",
                        source_date=record_date,
                        daily_change_pct=clean_float(raw_change),
                    )
                )
            pos += 3
        if len(records) == before_count:
            add_price_warning(refresh_warnings, f"生意社 {material['name']}（{material['id']}）价格表无有效价格，沿用已有历史。")
    return records


def fetch_foshan_aluminum_records(
    config: dict[str, Any], today: date, reference_warnings: list[str]
) -> list[PriceRecord]:
    materials = [item for item in config["materials"] if item.get("provider") == "lvdingjia_nanhai"]
    if not materials:
        return []
    # This provider is an independent local-market benchmark. In particular it
    # never supplies the existing aluminum or aluminum-derived proxy records.
    rows = collect_foshan_rows(FOSHAN_REFERENCE_CSV, today, reference_warnings)
    records: list[PriceRecord] = []
    for material in materials:
        for row in rows:
            records.append(
                PriceRecord(
                    date=row["date"],
                    material_id=material["id"],
                    material_name=material["name"],
                    category=material["category"],
                    price=float(row["price"]),
                    unit=material.get("unit", "元/吨"),
                    source=clean_text(row.get("source"), material.get("source_name", "")),
                    provider="lvdingjia_nanhai",
                    source_date=row["date"],
                    notes=material.get("notes", ""),
                    **reference_fields(row, material),
                )
            )
    return records


def load_manual_records(today: date) -> list[PriceRecord]:
    if not MANUAL_PRICE_CSV.exists():
        return []
    records: list[PriceRecord] = []
    with MANUAL_PRICE_CSV.open("r", encoding="utf-8-sig", newline="") as f:
        reader = csv.DictReader(f)
        for row in reader:
            price = clean_float(row.get("price"))
            if price is None:
                continue
            record_date = row.get("date") or today.isoformat()
            records.append(
                PriceRecord(
                    date=record_date,
                    material_id=row.get("material_id", "").strip(),
                    material_name=row.get("material_name", "").strip(),
                    category="供应商报价",
                    price=price,
                    unit=row.get("unit", "").strip(),
                    source=row.get("source", "供应商报价").strip(),
                    provider="manual",
                    source_date=record_date,
                    notes=row.get("notes", "").strip(),
                )
            )
    return records


def build_derived_records(config: dict[str, Any], base_records: list[PriceRecord]) -> list[PriceRecord]:
    by_material: dict[str, list[PriceRecord]] = defaultdict(list)
    for record in base_records:
        by_material[record.material_id].append(record)

    records: list[PriceRecord] = []
    for material in config["materials"]:
        if material.get("provider") != "derived_from":
            continue
        source_id = material.get("source_material_id")
        if not source_id:
            continue
        source_records = by_material.get(source_id, [])
        for source in source_records:
            records.append(
                PriceRecord(
                    date=source.date,
                    material_id=material["id"],
                    material_name=material["name"],
                    category=material["category"],
                    price=source.price,
                    unit=material.get("unit", source.unit),
                    source=material.get("source_name", f"{source.material_name}价格代理"),
                    provider="derived_from",
                    symbol=source.symbol,
                    source_date=source.source_date or source.date,
                    daily_change_pct=source.daily_change_pct,
                    near_contract_price=source.near_contract_price,
                    dominant_contract_price=source.dominant_contract_price,
                    dom_basis_rate=source.dom_basis_rate,
                    notes=material.get("notes", ""),
                )
            )
    return records


def merge_price_records(records: list[PriceRecord], config=None, published=None) -> pd.DataFrame:
    # The original price export is always read-only. Generic imports remain in memory.
    if config is None:
        frames = [pd.DataFrame([r.to_dict() for r in records])]
        if PRICE_CSV.exists():
            frames.insert(0, pd.read_csv(PRICE_CSV, encoding="utf-8-sig"))
        return pd.concat(frames, ignore_index=True).drop_duplicates(["date","material_id"],keep="last")
    sources = [quality.records(PRICE_CSV), quality.records(quality.SEED)]
    if published and published.get("quality_version", 0) >= quality.QUALITY_VERSION:
        quality.assert_public_payload(published)
        sources.append(published["history"])
    sources.extend([quality.records(quality.LEDGER), (r.to_dict() for r in records)])
    base, rejected = quality.resolve(config, sources, now_cn().date())
    winners = [PriceRecord(**r) for r in base]
    proxies = build_derived_records(config, winners)
    combined = pd.DataFrame([r.to_dict() for r in winners + proxies])
    if combined.empty:
        raise ValueError("No verified public observations")
    combined = combined.sort_values(["material_id","date"]).reset_index(drop=True)
    combined.attrs["excluded"] = rejected
    return combined


def read_published_history() -> dict:
    from verify_market_data import PUBLIC_DATA_URL, parse_public_payload
    response = requests.get(PUBLIC_DATA_URL, params={"ledger":time.time_ns()}, timeout=30)
    response.raise_for_status()
    return parse_public_payload(response.content.decode("utf-8-sig"))


def fetch_news(config: dict[str, Any], max_items: int = 50) -> tuple[list[dict[str, Any]], list[str]]:
    session = requests.Session()
    headers = {"User-Agent": "Mozilla/5.0"}
    seen: set[str] = set()
    items: list[dict[str, Any]] = []
    failed_queries: list[str] = []
    min_published = now_cn() - timedelta(days=14)
    queries = [str(query).strip() for query in config.get("news_queries", []) if str(query).strip()]
    material_keywords = {
        str(keyword).lower()
        for material in config.get("materials", [])
        for keyword in material.get("keywords", [])
        if str(keyword).strip()
    }
    global_keywords = {
        "commodity",
        "supply",
        "shipping",
        "freight",
        "tariff",
        "sanctions",
        "red sea",
        "oil",
        "metals",
        "大宗",
        "供应",
        "减产",
        "关税",
        "制裁",
        "红海",
        "中东",
        "原油",
        "运费",
    }
    required_keywords = material_keywords | global_keywords
    for query in queries:
        recent_query = f"{query} when:14d"
        url = (
            "https://news.google.com/rss/search?q="
            + quote_plus(recent_query)
            + "&hl=zh-CN&gl=CN&ceid=CN:zh-Hans"
        )
        try:
            response = session.get(url, headers=headers, timeout=20)
            response.raise_for_status()
            root = ET.fromstring(response.content)
        except Exception as exc:
            failed_queries.append(f"{query}: {type(exc).__name__}: {exc}")
            continue
        for item in root.findall(".//item")[:8]:
            title = (item.findtext("title") or "").strip()
            if not title or title in seen:
                continue
            lowered_title = title.lower()
            if any(keyword in lowered_title for keyword in NEWS_EXCLUDE_KEYWORDS):
                continue
            if not any(keyword in lowered_title for keyword in required_keywords):
                continue
            if title_has_stale_month(title, now_cn().date()):
                continue
            seen.add(title)
            link = (item.findtext("link") or "").strip()
            pub_raw = item.findtext("pubDate") or ""
            try:
                published_dt = email.utils.parsedate_to_datetime(pub_raw)
                published = published_dt.astimezone(TIMEZONE).isoformat()
            except Exception:
                published_dt = None
                published = pub_raw
            if published_dt and published_dt.astimezone(TIMEZONE) < min_published:
                continue
            source_el = item.find("source")
            source = source_el.text.strip() if source_el is not None and source_el.text else ""
            text = lowered_title
            up_hits = sum(1 for keyword in UP_KEYWORDS if keyword.lower() in text)
            down_hits = sum(1 for keyword in DOWN_KEYWORDS if keyword.lower() in text)
            signal = clamp(up_hits - down_hits, -3, 3)
            items.append(
                {
                    "title": title,
                    "link": link,
                    "source": source,
                    "published": published,
                    "query": query,
                    "signal": signal,
                }
            )
            if len(items) >= max_items:
                break
        if len(items) >= max_items:
            break
    items.sort(key=lambda x: x.get("published", ""), reverse=True)
    if items or not failed_queries:
        NEWS_JSON.write_text(json.dumps(items, ensure_ascii=False, indent=2), encoding="utf-8")

    warnings: list[str] = []
    if failed_queries and len(failed_queries) == len(queries):
        warnings.append(f"Google News RSS 全部查询失败：{failed_queries[0]}")
    elif failed_queries:
        warnings.append(f"Google News RSS 部分查询失败 {len(failed_queries)}/{len(queries)}，本次保留成功抓到的新闻。")
    return items, warnings


def load_cached_news(max_items: int = 50, max_age_days: int = 14) -> list[dict[str, Any]]:
    if not NEWS_JSON.exists():
        return []
    try:
        payload = json.loads(NEWS_JSON.read_text(encoding="utf-8"))
    except Exception:
        return []
    if not isinstance(payload, list):
        return []

    min_published = now_cn() - timedelta(days=max_age_days)
    cached: list[dict[str, Any]] = []
    for item in payload:
        if not isinstance(item, dict):
            continue
        published_raw = str(item.get("published") or "").strip()
        if published_raw:
            try:
                published_dt = datetime.fromisoformat(published_raw)
                if published_dt.tzinfo is None:
                    published_dt = published_dt.replace(tzinfo=TIMEZONE)
                if published_dt.astimezone(TIMEZONE) < min_published:
                    continue
            except Exception:
                pass
        cached.append(item)
    return cached[:max_items]


def title_has_stale_month(title: str, today: date) -> bool:
    months = [int(match.group(1)) for match in re.finditer(r"(?<!\d)(1[0-2]|[1-9])月", title)]
    if not months:
        return False
    allowed = {today.month, (today.month - 1) or 12}
    return all(month not in allowed for month in months)


def news_signal_for_material(material: dict[str, Any], news: list[dict[str, Any]]) -> tuple[float, list[dict[str, Any]]]:
    # Chinese text has no spaces around codes. Guard the Latin edges only:
    # PC塑料 matches PC, but PCB, PCBA and unrelated English words do not.
    patterns = []
    for keyword in material.get("keywords", []):
        term = str(keyword).strip()
        if not term:
            continue
        left = r"(?<![A-Za-z0-9])" if term[0].isascii() and term[0].isalnum() else ""
        right = r"(?![A-Za-z0-9])" if term[-1].isascii() and term[-1].isalnum() else ""
        patterns.append(re.compile(left + re.escape(term) + right, re.IGNORECASE))
    matched: list[dict[str, Any]] = []
    signal = 0.0
    seen = set()
    for item in news:
        title = clean_text(item.get("title"))
        if title not in seen and any(pattern.search(title) for pattern in patterns):
            seen.add(title)
            matched.append(item)
            signal += clean_float(item.get("signal")) or 0.0
    return clamp(signal, -4, 4), matched[:4]


MAX_BASE_LAG_DAYS = 3  # Natural-day target. Permit an ordinary weekend, never an arbitrary older quote.
MIN_VOLATILITY_OBSERVATIONS = 10


def comparison_base(group: pd.DataFrame, current_date: date, days: int) -> tuple[str | None, float | None]:
    """Last genuine quote at/before the target, with an explicit maximum displacement."""
    target = current_date - timedelta(days=days)
    prior = group[group["_date"] <= target]
    if prior.empty:
        return None, None
    row = prior.iloc[-1]
    price = clean_float(row["price"])
    if price is None or price <= 0 or (target - row["_date"]).days > MAX_BASE_LAG_DAYS:
        return None, None
    return row["_date"].isoformat(), price


def pct_since(group: pd.DataFrame, current_date: date, current_price: float, days: int) -> float | None:
    _, old_price = comparison_base(group, current_date, days)
    if old_price is None or current_price <= 0:
        return None
    return (current_price / old_price - 1) * 100


def daily_change(group: pd.DataFrame, latest_row: pd.Series) -> float | None:
    # Some published "change" columns are relative to a different reference
    # date. Preserve them for audit, never substitute them for adjacent prices.
    if len(group) < 2:
        return None
    return pct_since(group, latest_row["_date"], float(latest_row["price"]), 1)


def volatility_30d(group: pd.DataFrame) -> float | None:
    if group.empty:
        return None
    last = group.iloc[-1]["_date"]
    recent = group[group["_date"] > last - timedelta(days=30)]
    if len(recent) < MIN_VOLATILITY_OBSERVATIONS:
        return None
    gaps = pd.to_datetime(recent["_date"]).diff().dt.days
    # Do not count a return across a long data gap as one daily change.
    returns = recent["price"].astype(float).pct_change(fill_method=None)[gaps.between(1, 1 + MAX_BASE_LAG_DAYS)]
    if len(returns) < MIN_VOLATILITY_OBSERVATIONS - 1:
        return None
    return clean_float(returns.std() * 100)


def is_independent(item: dict[str, Any]) -> bool:
    return item.get("provider") not in {"derived_from", "manual"} and not item.get("source_material_id")


def is_today_source(item: dict[str, Any], day: str) -> bool:
    return is_independent(item) and item.get("date") == day and (item.get("source_date") or day) == day


def is_weighted(item: dict[str, Any]) -> bool:
    return (not item.get("reference_only") and item.get("provider") != "manual"
            and float(item.get("impact_weight", 1)) > 0)


def make_latest(config: dict[str, Any], prices: pd.DataFrame, news: list[dict[str, Any]]) -> tuple[list[dict[str, Any]], dict[str, Any]]:
    if prices.empty:
        return [], {}

    as_of = now_cn().date()
    prices = prices.copy()
    prices["_date"] = pd.to_datetime(prices["date"], errors="coerce").dt.date
    prices["price"] = pd.to_numeric(prices["price"], errors="coerce")
    prices = prices.dropna(subset=["_date", "price"])
    prices = prices[(prices["_date"] <= as_of) & (prices["price"] > 0) & (prices["price"] < math.inf)]

    by_id = {item["id"]: item for item in config["materials"]}
    latest_rows: list[dict[str, Any]] = []

    for material_id, group in prices.sort_values(["material_id", "_date"]).groupby("material_id"):
        group = group.sort_values("_date").drop_duplicates("_date", keep="last")
        row = group.iloc[-1]
        current_price = float(row["price"])
        current_date = row["_date"]
        material = by_id.get(material_id, {})
        for field in ("unit", "tax_basis"):
            if field in group:
                group = group[group[field].fillna("") == clean_text(row.get(field))]
        bases = {f"{days}d": comparison_base(group, current_date, days) for days in (1, 7, 30, 90)}
        def change(key: str) -> float | None:
            base = bases[key][1]
            return (current_price / base - 1) * 100 if base is not None else None
        change_1d, change_7d, change_30d, change_90d = (change(k) for k in ("1d", "7d", "30d", "90d"))
        vol = volatility_30d(group)

        future_premium_pct = None
        dominant = clean_float(row.get("dominant_contract_price"))
        if dominant is not None and dominant > 0 and current_price:
            future_premium_pct = (dominant / current_price - 1) * 100

        _, matched_news = news_signal_for_material(material, news) if material else (0.0, [])
        # News and volatility are separate evidence, not proof of a price rise.
        missing = [str(d) for d in (7, 30, 90) if bases[f"{d}d"][1] is None]
        reasons = []
        if missing:
            reasons.append("缺少" + "、".join(missing) + "日有效基期")
        if vol is None:
            reasons.append("近30日连续报价样本不足")
        if len(pd.bdate_range(current_date + timedelta(days=1), as_of)) >= 3:
            reasons.append("报价已滞后至少3个工作日，休市情况待核")
        score = 50.0
        if change_7d is not None:
            score += clamp(change_7d, -12, 12) * 1.1
        if change_30d is not None:
            score += clamp(change_30d, -25, 25) * 0.45
        if change_90d is not None:
            score += clamp(change_90d, -40, 40) * 0.18
        if future_premium_pct is not None:
            score += clamp(future_premium_pct * 1.8, -6, 6)
        risk_score = None if reasons else int(round(clamp(score, 5, 95)))

        if risk_score is None:
            risk_level = "待核"
        elif risk_score >= config["settings"]["high_risk_threshold"]:
            risk_level = "高"
        elif risk_score >= config["settings"]["medium_risk_threshold"]:
            risk_level = "中偏高"
        elif risk_score >= 45:
            risk_level = "观察"
        else:
            risk_level = "低"

        if change_7d is None or change_30d is None:
            trend = "待核"
        elif change_30d > 3:
            trend = "上行"
        elif change_30d is not None and change_30d < -3:
            trend = "下行"
        elif change_7d is not None and change_7d > 1:
            trend = "短线上行"
        elif change_7d is not None and change_7d < -1:
            trend = "短线下行"
        else:
            trend = "震荡"

        latest_rows.append(
            {
                "material_id": material_id,
                "material_name": clean_text(row.get("material_name"), material.get("name", material_id)),
                "category": clean_text(row.get("category"), material.get("category", "")),
                "date": current_date.isoformat(),
                "price": round(current_price, 4),
                "unit": clean_text(row.get("unit"), material.get("unit", "")),
                "source": clean_text(row.get("source")),
                "provider": clean_text(row.get("provider")),
                "symbol": clean_text(row.get("symbol")),
                "source_date": clean_text(row.get("source_date"), current_date.isoformat()),
                "source_material_id": material.get("source_material_id"),
                "base_dates": {k: pair[0] for k, pair in bases.items()},
                "base_prices": {k: pair[1] for k, pair in bases.items()},
                "source_change_pct": clean_float(row.get("daily_change_pct")),
                "change_1d": round(change_1d, 2) if change_1d is not None else None,
                "change_7d": round(change_7d, 2) if change_7d is not None else None,
                "change_30d": round(change_30d, 2) if change_30d is not None else None,
                "change_90d": round(change_90d, 2) if change_90d is not None else None,
                "volatility_30d": round(vol, 2) if vol is not None else None,
                "volatility_sample_count": int((group["_date"] > current_date - timedelta(days=30)).sum()),
                "future_premium_pct": round(future_premium_pct, 2) if future_premium_pct is not None else None,
                "risk_score": risk_score,
                "up_probability": risk_score,  # Backward-compatible field name; not a calibrated probability.
                "risk_note": "，".join(reasons),
                "risk_level": risk_level,
                "trend": trend,
                "impact_weight": material.get("impact_weight", 1),
                "reference_only": material.get("reference_only", False),
                "required_for_publication": material.get("required_for_publication", True),
                "matched_news": matched_news,
                "notes": clean_text(row.get("notes")),
                **reference_fields(row, material),
            }
        )

    day = as_of.isoformat()
    independent = [r for r in latest_rows if is_independent(r)]
    today_rows = [r for r in independent if is_today_source(r, day)]
    weighted = [r for r in latest_rows if is_weighted(r)]
    weight_sum = sum(float(r["impact_weight"]) for r in weighted)
    quoted_weight = sum(float(r["impact_weight"]) for r in weighted if r["date"] == day and r["source_date"] == day)
    valid = [r for r in weighted if r["risk_score"] is not None]
    pressure_index = None
    if weight_sum and len(valid) == len(weighted):
        pressure_index = round(sum(float(r["impact_weight"]) * r["risk_score"] for r in valid) / weight_sum, 1)
    high_risk_count = sum(1 for r in independent if r["risk_level"] == "高")
    news_risk = sum(1 for item in news[:20] if item.get("signal", 0) > 0)

    warnings = []
    unresolved = [r["material_name"] for r in independent if r["risk_score"] is None]
    if unresolved:
        warnings.append("报价或历史暂不足，暂停评分：" + "、".join(unresolved) + "。")
    if len(valid) != len(weighted):
        warnings.append("部分计权品种未达到评分要求，暂不计算采购压力总分。")
    summary = {
        "as_of_date": day,
        "pressure_index": pressure_index,
        "quality_warnings": warnings,
        "index_coverage_pct": round(100 * quoted_weight / weight_sum, 2) if weight_sum else None,
        "index_quoted_weight": quoted_weight,
        "index_total_weight": weight_sum,
        "independent_count": len(independent),
        "today_independent_count": len(today_rows),
        "rising_count": sum(1 for r in today_rows if (r.get("change_1d") or 0) > 0),
        "falling_count": sum(1 for r in today_rows if (r.get("change_1d") or 0) < 0),
        "high_risk_count": high_risk_count,
        "tracked_count": len(latest_rows),
        "news_risk_count": news_risk,
    }
    summary.update(build_trade_date_summary(latest_rows))
    latest_rows.sort(key=lambda item: (item["risk_level"] != "高", -(item["risk_score"] or 0), item["material_name"]))
    return latest_rows, summary


def make_history(prices: pd.DataFrame, start_date: date) -> list[dict[str, Any]]:
    if prices.empty:
        return []
    df = prices.copy()
    df["_date"] = pd.to_datetime(df["date"], errors="coerce").dt.date
    df = df[df["_date"] >= start_date]
    df = df.sort_values(["material_id", "_date"])
    return [
        {
            "date": row["date"],
            "material_id": row["material_id"],
            "material_name": clean_text(row.get("material_name"), row["material_id"]),
            "price": round(float(row["price"]), 4),
            "unit": clean_text(row.get("unit")),
            "source": clean_text(row.get("source")),
            "provider": clean_text(row.get("provider")),
            "source_date": clean_text(row.get("source_date"), row["date"]),
            "notes": clean_text(row.get("notes")),
            "dominant_contract_price": clean_float(row.get("dominant_contract_price")),
            **reference_fields(row),
        }
        for _, row in df.iterrows()
    ]


def make_index_history(history: list[dict[str, Any]], latest: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Fixed basket. Only include dates when every weighted item was quoted."""
    weights = {r["material_id"]: float(r.get("impact_weight", 1)) for r in latest if is_weighted(r)}
    units = {r["material_id"]: r.get("unit") for r in latest}
    by_date: dict[str, dict[str, float]] = defaultdict(dict)
    for row in history:
        material_id = row["material_id"]
        if material_id not in weights or row.get("source_date") not in (None, "", row["date"]):
            continue
        if units.get(material_id) and row.get("unit") != units[material_id]:
            continue
        price = clean_float(row.get("price"))
        if price is not None and price > 0:
            by_date[row["date"]][material_id] = price
    weight_sum = sum(weights.values())
    base_date = None
    result = []
    for day, values in sorted(by_date.items()):
        if len(values) != len(weights):
            continue
        if base_date is None:
            base_date = day
        index_value = sum(values[k] / by_date[base_date][k] * weight for k, weight in weights.items()) * 100 / weight_sum
        result.append({"date": day, "value": round(index_value, 2), "base_date": base_date})
    return result


def attach_index_metadata(summary: dict[str, Any], index_history: list[dict[str, Any]]) -> None:
    summary["index_base_date"] = index_history[0].get("base_date", index_history[0]["date"]) if index_history else None
    summary["index_as_of_date"] = index_history[-1]["date"] if index_history else None
    if not index_history:
        summary.setdefault("quality_warnings", []).append("缺少全篮同日报价，暂不展示综合价格指数。")
    elif summary.get("index_as_of_date") != summary.get("as_of_date"):
        summary.setdefault("quality_warnings", []).append(
            f"综合指数仅使用全部计权品种均有报价的日期，最近完整日期为 {index_history[-1]['date']}。"
        )


def make_history_coverage(config: dict[str, Any], history: list[dict[str, Any]], start_date: date) -> list[dict[str, Any]]:
    by_material: dict[str, list[dict[str, Any]]] = defaultdict(list)
    for row in history:
        by_material[row["material_id"]].append(row)

    coverage: list[dict[str, Any]] = []
    for material in config.get("materials", []):
        material_id = material["id"]
        rows = sorted(by_material.get(material_id, []), key=lambda row: row["date"])
        first_date = rows[0]["date"] if rows else None
        last_date = rows[-1]["date"] if rows else None
        first_dt = date.fromisoformat(first_date) if first_date else None
        is_full = bool(first_dt and first_dt <= start_date + timedelta(days=7))
        coverage.append(
            {
                "material_id": material_id,
                "material_name": material.get("name", material_id),
                "target_start_date": start_date.isoformat(),
                "first_date": first_date,
                "last_date": last_date,
                "count": len(rows),
                "provider": material.get("provider", ""),
                "source_name": material.get("source_name", ""),
                "full_from_target": is_full,
            }
        )
    return coverage


def make_brief(config: dict[str, Any], latest: list[dict[str, Any]], summary: dict[str, Any], news: list[dict[str, Any]]) -> dict[str, Any]:
    day = summary.get("as_of_date") or now_cn().date().isoformat()
    today_rows = [item for item in latest if is_today_source(item, day)]
    top_risers = sorted(
        [item for item in today_rows if (item.get("change_1d") or 0) > 0],
        key=lambda item: item.get("change_1d") or 0,
        reverse=True,
    )[:5]
    top_fallers = sorted(
        [item for item in today_rows if (item.get("change_1d") or 0) < 0],
        key=lambda item: item.get("change_1d") or 0,
    )[:5]
    high_risk = [item for item in latest if is_independent(item) and item.get("risk_level") == "高"]

    actions: list[str] = []
    for item in high_risk[:4]:
        actions.append(
            f"{item['material_name']}上涨压力{item['up_probability']}分（报价日 {item['date']}），建议核对未锁价订单、供应商交期和可替代料。"
        )
    if not actions:
        actions.append("已评分的独立行情中暂无高风险品种。未评分或仍待更新的品种请单独核价。")

    return {
        "date": day,
        "summary": summary,
        "top_risers": top_risers,
        "top_fallers": top_fallers,
        "high_risk": high_risk,
        "actions": actions,
        "news": news[:10],
        "cost_buckets": config.get("cost_buckets", []),
    }


def render_brief_markdown(brief: dict[str, Any]) -> str:
    day = brief["date"]
    trade_date_note = format_trade_date_coverage_note(brief["summary"])
    summary = brief["summary"]
    pressure = summary.get("pressure_index")
    lines = [
        f"# 大宗商品价格监测简报 {day}",
        "",
        "## 总览",
        f"- 采购成本压力评分 {pressure}/100" if pressure is not None else "- 采购成本压力评分待核",
        f"- 高风险独立行情 {summary.get('high_risk_count', 0)} 项",
        f"- 当日独立行情已更新 {summary.get('today_independent_count', 0)}/{summary.get('independent_count', 0)} 项，"
        f"上涨 {summary.get('rising_count', 0)} 项，下跌 {summary.get('falling_count', 0)} 项",
        f"- 含代理指标共跟踪 {summary.get('tracked_count', 0)} 项",
    ]
    if summary.get("index_coverage_pct") is not None:
        lines.append(f"- 当日综合指数实报权重覆盖 {summary['index_coverage_pct']:.2f}%，只在计权品种全部到价时更新。")
    if trade_date_note:
        lines.append(f"- 行情日期覆盖 {trade_date_note}")
    refresh_warnings = [w for key in ("refresh_warnings", "reference_warnings", "quality_warnings")
                        for w in (summary.get(key) or [])]
    if refresh_warnings:
        lines.extend(["", "## 刷新告警"])
        for warning in refresh_warnings:
            lines.append(f"- {warning}")
    lines.extend(["", "## 高风险品种"])
    if brief["high_risk"]:
        for item in brief["high_risk"]:
            lines.append(
                f"- {item['material_name']} {item['price']}{item['unit']}（{item['date']}），"
                f"30日{fmt_pct(item.get('change_30d'))}，上涨压力{item['up_probability']}分，趋势{item['trend']}"
            )
    else:
        lines.append("- 已评分的独立行情中暂无高风险品种。")

    lines.extend(["", "## 今日涨幅靠前"])
    for item in brief["top_risers"]:
        lines.append(f"- {item['material_name']} {fmt_pct(item.get('change_1d'))}，{item['price']}{item['unit']}（{item['date']}）")
    if not brief["top_risers"]:
        lines.append("- 暂无当日可比上涨行情。")

    lines.extend(["", "## 今日跌幅靠前"])
    for item in brief["top_fallers"]:
        lines.append(f"- {item['material_name']} {fmt_pct(item.get('change_1d'))}，{item['price']}{item['unit']}（{item['date']}）")
    if not brief["top_fallers"]:
        lines.append("- 暂无当日可比下跌行情。")

    lines.extend(["", "## 采购动作"])
    for action in brief["actions"]:
        lines.append(f"- {action}")

    lines.extend(["", "## 新闻风险"])
    if brief["news"]:
        for item in brief["news"]:
            source = f" - {item['source']}" if item.get("source") else ""
            lines.append(f"- {item['title']}{source}")
    else:
        lines.append("- 暂未抓取到新闻。")

    lines.extend(
        [
            "",
            "> 上涨压力为规则评分，尚未校准为未来涨价概率。请结合实际报价、账期、物流和规格核对采购成本。",
            "",
        ]
    )
    return "\n".join(lines)


def write_brief_markdown(brief: dict[str, Any]) -> Path:
    path = BRIEFS_DIR / f"{brief['date']}.md"
    path.write_text(render_brief_markdown(brief), encoding="utf-8")
    return path


def format_trade_date_coverage_note(summary: dict[str, Any]) -> str:
    total_count = int(summary.get("tracked_count") or 0)
    latest_trade_date = summary.get("latest_trade_date")
    latest_count = int(summary.get("latest_trade_date_count") or 0)
    dominant_trade_date = summary.get("dominant_trade_date")
    dominant_count = int(summary.get("dominant_trade_date_count") or 0)
    if not latest_trade_date or not total_count:
        return ""
    if summary.get("mixed_trade_dates") and latest_count < total_count:
        if dominant_trade_date and dominant_trade_date != latest_trade_date:
            return (
                f"{latest_count}/{total_count} 个品类已到 {latest_trade_date}，"
                f"{dominant_count} 个主行情品类仍停留在 {dominant_trade_date}"
            )
        return f"{latest_count}/{total_count} 个品类已到 {latest_trade_date}，其余仍为更早交易日"
    return f"{latest_trade_date} 已覆盖 {latest_count}/{total_count} 个品类"


def fmt_pct(value: Any) -> str:
    number = clean_float(value)
    if number is None:
        return "-"
    sign = "+" if number > 0 else ""
    return f"{sign}{number:.2f}%"


def build_trade_date_summary(latest_rows: list[dict[str, Any]]) -> dict[str, Any]:
    dates = [str(item.get("date", "")).strip() for item in latest_rows if str(item.get("date", "")).strip()]
    if not dates:
        return {
            "latest_trade_date": None,
            "latest_trade_date_count": 0,
            "dominant_trade_date": None,
            "dominant_trade_date_count": 0,
            "mixed_trade_dates": False,
            "trade_date_distribution": [],
        }

    counts = Counter(dates)
    latest_trade_date = max(counts)
    latest_trade_date_count = counts.get(latest_trade_date, 0)
    dominant_trade_date, dominant_trade_date_count = max(counts.items(), key=lambda item: (item[1], item[0]))
    distribution = [
        {"date": trade_date, "count": count}
        for trade_date, count in sorted(counts.items(), key=lambda item: (item[1], item[0]), reverse=True)
    ]
    return {
        "latest_trade_date": latest_trade_date,
        "latest_trade_date_count": latest_trade_date_count,
        "dominant_trade_date": dominant_trade_date,
        "dominant_trade_date_count": dominant_trade_date_count,
        "mixed_trade_dates": len(counts) > 1,
        "trade_date_distribution": distribution,
    }


def write_dashboard_data(
    config: dict[str, Any],
    latest: list[dict[str, Any]],
    summary: dict[str, Any],
    history: list[dict[str, Any]],
    history_coverage: list[dict[str, Any]],
    index_history: list[dict[str, Any]],
    news: list[dict[str, Any]],
    brief: dict[str, Any],
) -> None:
    payload = {
        "quality_version": quality.QUALITY_VERSION,
        "history_digest": quality.digest(history),
        "generated_at": now_cn().isoformat(),
        "currency": config["settings"].get("base_currency", "CNY"),
        "latest_trade_date": summary.get("latest_trade_date"),
        "latest_trade_date_count": summary.get("latest_trade_date_count", 0),
        "dominant_trade_date": summary.get("dominant_trade_date"),
        "dominant_trade_date_count": summary.get("dominant_trade_date_count", 0),
        "mixed_trade_dates": bool(summary.get("mixed_trade_dates")),
        "trade_date_distribution": summary.get("trade_date_distribution", []),
        "summary": summary,
        "latest": latest,
        "history": history,
        "history_coverage": history_coverage,
        "index_history": index_history,
        "news": news[:30],
        "brief": brief,
        "cost_buckets": config.get("cost_buckets", []),
        "manual_watch_items": config.get("manual_watch_items", []),
        "sources": [
            "AKShare 期货现货与基差接口",
            "生意社商品基准价公开页面",
            "大沥铝材网·南海灵通（含票）公开参考 https://www.lvdingjia.com/price/nanhai1/",
            "上游价格代理指标",
            "Google News RSS",
        ],
    }
    quality.assert_public_payload(payload)
    if LATEST_JSON.exists():
        prior = json.loads(LATEST_JSON.read_text(encoding="utf-8-sig"))
        from verify_market_data import verify_payload
        verify_payload(payload, prior, set())
        lost = quality.lost_history(prior, payload)
        if lost:
            raise ValueError(f"Refusing incomplete history: {lost}")
    serialized = json.dumps(payload, ensure_ascii=False, indent=2, allow_nan=False)
    # Immutable per-run evidence: retain the actual inputs shown to the buyer.
    batch = now_cn().strftime("%Y%m%d/%H%M%S_%f")
    evidence = {k:payload[k] for k in ("quality_version","generated_at","history_digest","summary","latest")}
    quality.atomic_text(RUNTIME_DIR/"market_runs"/(batch+".json"), json.dumps(evidence,ensure_ascii=False,allow_nan=False))
    quality.atomic_text(LATEST_JSON, serialized)
    quality.atomic_text(DASHBOARD_DATA, "window.COMMODITY_MONITOR_DATA = " + serialized + ";\n")


def main() -> int:
    parser = argparse.ArgumentParser(description="Daily commodity price monitor")
    parser.add_argument("--backfill-days", type=int, default=None, help="Days of history to refresh")
    parser.add_argument("--history-start", default=None, help="Start date for verified history, YYYY-MM-DD")
    parser.add_argument("--no-news", action="store_true", help="Skip news RSS fetch")
    parser.add_argument("--restore-published", action="store_true", help="Import verified public history before a stateless CI build")
    args = parser.parse_args()

    ensure_dirs()
    lock_dir = acquire_refresh_lock()
    try:
        config = load_config()
        today = now_cn().date()
        history_start_text = args.history_start or config["settings"].get("history_start_date")
        if args.backfill_days is not None:
            start = today - timedelta(days=args.backfill_days)
        elif history_start_text:
            start = date.fromisoformat(history_start_text)
        else:
            start = today - timedelta(days=int(config["settings"].get("lookback_days", 180)))

        log_status(f"Refreshing commodity data: {start.isoformat()} to {today.isoformat()}")
        records: list[PriceRecord] = []
        refresh_warnings: list[str] = []
        reference_warnings: list[str] = []

        try:
            log_status("Fetching AKShare basis data...")
            akshare_records = fetch_akshare_records(config, start, today, refresh_warnings)
            log_status(f"AKShare basis records: {len(akshare_records)}")
            records.extend(akshare_records)
        except Exception as exc:
            warning = f"AKShare basis fetch failed: {type(exc).__name__}: {exc}"
            refresh_warnings.append(warning)
            log_status(warning, stream=sys.stderr)

        try:
            log_status("Fetching Sunsirs basis pages...")
            sunsirs_records = fetch_sunsirs_vane_records(config, today, refresh_warnings)
            log_status(f"Sunsirs basis records: {len(sunsirs_records)}")
            records.extend(sunsirs_records)
        except Exception as exc:
            warning = f"Sunsirs basis fetch failed: {type(exc).__name__}: {exc}"
            refresh_warnings.append(warning)
            log_status(warning, stream=sys.stderr)

        try:
            log_status("Fetching independent Foshan/Nanhai aluminum reference...")
            foshan_records = fetch_foshan_aluminum_records(config, today, reference_warnings)
            log_status(f"Foshan aluminum reference records: {len(foshan_records)}")
            records.extend(foshan_records)
        except Exception as exc:
            # Optional source diagnostics must not request a full-site repair.
            warning = f"佛山铝价公开参考获取失败，保留原有真实交易日：{type(exc).__name__}: {exc}"
            reference_warnings.append(warning)
            log_status(warning, stream=sys.stderr)

        # Supplier observations belong to the local procurement workflow only.
        published = read_published_history() if args.restore_published else None
        if not records:
            log_status("No price records were fetched.", stream=sys.stderr)
            return 2

        log_status("Merging price history...")
        prices = merge_price_records(records, config, published)
        cached_news = load_cached_news()
        if args.no_news:
            news = cached_news
            warning = "本次跳过新闻抓取（--no-news），沿用最近一次有效新闻。"
            refresh_warnings.append(warning)
            log_status(warning)
        else:
            try:
                log_status("Fetching Google News RSS...")
                news, news_warnings = fetch_news(config)
                refresh_warnings.extend(news_warnings)
                for warning in news_warnings:
                    log_status(warning, stream=sys.stderr)
                if not news and cached_news:
                    news = cached_news
                    warning = f"本次未抓到有效新闻，沿用最近一次有效新闻 {len(news)} 条。"
                    refresh_warnings.append(warning)
                    log_status(warning, stream=sys.stderr)
                log_status(f"News items kept: {len(news)}")
            except Exception as exc:
                warning = f"新闻抓取失败：{type(exc).__name__}: {exc}"
                if cached_news:
                    news = cached_news
                    warning += f" 已沿用最近一次有效新闻 {len(news)} 条。"
                else:
                    news = []
                refresh_warnings.append(warning)
                log_status(warning, stream=sys.stderr)
        latest, summary = make_latest(config, prices, news)
        all_history = make_history(prices, date(2024,1,1))
        history = [r for r in all_history if r["date"] >= start.isoformat()]
        history_coverage = make_history_coverage(config, history, start)
        index_history = [r for r in make_index_history(all_history, latest) if r["date"] >= start.isoformat()]
        attach_index_metadata(summary,index_history)
        summary["quarantined_rows"] = prices.attrs.get("excluded", {})
        summary["history_start_date"] = start.isoformat()
        if refresh_warnings:
            summary["refresh_warnings"] = refresh_warnings
        if reference_warnings:
            summary["reference_warnings"] = reference_warnings
        brief = make_brief(config, latest, summary, news)
        write_dashboard_data(config, latest, summary, history, history_coverage, index_history, news, brief)
        if not prices.empty:
            quality.atomic_text(quality.LEDGER, prices.to_csv(index=False), "utf-8-sig")
        brief_path = write_brief_markdown(brief)

        log_status(f"Derived ledger: {quality.LEDGER}")
        log_status(f"Generated dashboard data: {DASHBOARD_DATA}")
        log_status(f"Generated brief: {brief_path}")
        log_status(f"Procurement pressure index: {summary.get('pressure_index')}/100")
        return 0
    finally:
        release_refresh_lock(lock_dir)


if __name__ == "__main__":
    raise SystemExit(main())
