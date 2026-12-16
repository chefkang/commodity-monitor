"""Public Foshan/Nanhai tax-included aluminum reference; never changes quote dates.

Only --record writes the controlled CSV. Online collection is best effort and
does not turn a failed direct request into a claim that the site was refreshed.
"""
from __future__ import annotations

import argparse
import csv
import hashlib
import json
import math
import os
import re
import shutil
import sys
import tempfile
import time
from datetime import date, datetime
from decimal import Decimal, InvalidOperation
from pathlib import Path
from typing import Any
from urllib.parse import parse_qs, urljoin, urlsplit
from zoneinfo import ZoneInfo

import requests
from bs4 import BeautifulSoup


ROOT = Path(__file__).resolve().parents[1]
TIMEZONE = ZoneInfo("Asia/Shanghai")
HOME_URL = "https://www.lvdingjia.com/"
PRODUCT_ID = "01ecbbfc-bf00-cb69-2a45-6a0b75b0d9dc"
SOURCE_NAME = "大沥铝材网·南海灵通（含票）"
DEFAULT_CACHE = Path("data/public_references/foshan_aluminum.csv")
FIELDS = ("date", "price", "price_low", "price_high", "change_amount", "tax_basis", "source", "source_url", "observed_at")
NUMERIC_FIELDS = ("price", "price_low", "price_high")


def now_cn() -> datetime:
    return datetime.now(TIMEZONE)


def resolve_cache_path(cache_path: str | Path | None = None) -> Path:
    candidate = Path(cache_path) if cache_path is not None else DEFAULT_CACHE
    return (candidate if candidate.is_absolute() else ROOT / candidate).resolve()


def _decimal(value: Any, label: str) -> Decimal:
    if isinstance(value, bool):
        raise ValueError(f"{label} must be a finite number")
    try:
        result = Decimal(str(value).strip())
    except (InvalidOperation, ValueError) as exc:
        raise ValueError(f"{label} must be a finite number") from exc
    if not result.is_finite():
        raise ValueError(f"{label} must be a finite number")
    converted = float(result)
    if not math.isfinite(converted) or (result != 0 and converted == 0):
        raise ValueError(f"{label} is outside the supported finite numeric range")
    return result


def validate_source_url(value: str, quote_date: date | None = None) -> str:
    """Accept only verified public source routes, never another market ID."""
    parsed = urlsplit(str(value).strip())
    if parsed.scheme != "https" or parsed.username or parsed.password or parsed.fragment:
        raise ValueError("source_url must be an official HTTPS public reference URL")
    try:
        port = parsed.port
    except ValueError as exc:
        raise ValueError("Invalid source_url port") from exc
    if port not in (None, 443):
        raise ValueError("Unrecognized source_url port")
    host = (parsed.hostname or "").lower()
    if host in {"www.lvdingjia.com", "lvdingjia.com"}:
        if parsed.query:
            raise ValueError("Unrecognized query on Chinese source URL")
        path = parsed.path or "/"
        if path == "/" or path in {"/price/nanhai1", "/price/nanhai1/"}:
            return str(value).strip()
        match = re.fullmatch(r"/price/nanhai1/(\d{8})\.htm", path)
        if match:
            linked_day = datetime.strptime(match.group(1), "%Y%m%d").date()
            if quote_date is not None and linked_day != quote_date:
                raise ValueError("source_url quote date does not match record date")
            return str(value).strip()
    if host == "global.lvdingjia.com" and parsed.path in {"/search", "/search/", "/en/search", "/en/search/", "/tc/search", "/tc/search/"}:
        query = parse_qs(parsed.query, keep_blank_values=True)
        if set(query) <= {"id", "long"} and query.get("id") == [PRODUCT_ID]:
            if "long" not in query or (len(query["long"]) == 1 and query["long"][0] in {"3", "5", "7", "30", "90"}):
                return str(value).strip()
    raise ValueError("source_url is not the verified nanhai1 tax-included reference")


def validate_record(row: dict[str, Any], today: date) -> dict[str, Any]:
    raw_date = str(row.get("date", ""))
    if not re.fullmatch(r"\d{4}-\d{2}-\d{2}", raw_date):
        raise ValueError("date must be YYYY-MM-DD")
    quote_date = date.fromisoformat(raw_date)
    if quote_date > today:
        raise ValueError("Quote date cannot be in the future")
    numbers = {key: _decimal(row.get(key), key) for key in NUMERIC_FIELDS}
    change = row.get("change_amount")
    checked_change = None if change in (None, "") else float(_decimal(change, "change_amount"))
    low, price, high = (numbers[key] for key in ("price_low", "price", "price_high"))
    if low <= 0 or not low <= price <= high:
        raise ValueError("Require 0 < price_low <= price <= price_high")
    if abs(price - (low + high) / 2) > Decimal("0.01"):
        raise ValueError("Average price must match the low/high midpoint")
    if row.get("tax_basis") != "含票":
        raise ValueError("Only the exact tax-included reference is accepted")
    if row.get("source") != SOURCE_NAME:
        raise ValueError("Unrecognized public reference source")
    source_url = validate_source_url(str(row.get("source_url", "")), quote_date)
    try:
        observed = datetime.fromisoformat(str(row.get("observed_at", "")).replace("Z", "+00:00"))
    except ValueError as exc:
        raise ValueError("observed_at must be an ISO timestamp with timezone") from exc
    if observed.tzinfo is None or observed.utcoffset() is None:
        raise ValueError("observed_at must include a timezone")
    observed_day = observed.astimezone(TIMEZONE).date()
    if observed_day < quote_date or observed_day > today:
        raise ValueError("observed_at must be between the quote date and today")
    return {
        "date": quote_date.isoformat(), **{key: float(value) for key, value in numbers.items()}, "change_amount": checked_change,
        "tax_basis": "含票", "source": SOURCE_NAME, "source_url": source_url,
        "observed_at": observed.isoformat(),
    }


def _warn(warnings: list[str] | None, message: str) -> None:
    if warnings is not None and message not in warnings:
        warnings.append(message)


def read_reference_rows(cache_path: str | Path | None, today: date, warnings: list[str] | None = None, *, strict: bool = False) -> list[dict[str, Any]]:
    path = resolve_cache_path(cache_path)
    if not path.exists():
        return []
    rows: dict[str, dict[str, Any]] = {}
    try:
        with path.open("r", encoding="utf-8-sig", newline="") as stream:
            reader = csv.DictReader(stream)
            if reader.fieldnames != list(FIELDS):
                raise ValueError("Public reference CSV columns do not match the verified schema")
            for line_number, raw in enumerate(reader, 2):
                try:
                    row = validate_record(raw, today)
                    if row["date"] in rows:
                        raise ValueError(f"Duplicate quote date {row['date']}")
                    rows[row["date"]] = row
                except (ValueError, TypeError) as exc:
                    if strict:
                        raise ValueError(f"CSV line {line_number}: {exc}") from exc
                    _warn(warnings, f"佛山铝价公开参考第{line_number}行校验失败，未采用该行：{exc}")
    except (OSError, UnicodeError, ValueError, csv.Error) as exc:
        if strict:
            raise ValueError(f"Cannot safely update reference CSV: {exc}") from exc
        _warn(warnings, f"佛山铝价公开参考CSV读取失败：{exc}")
        return []
    return sorted(rows.values(), key=lambda row: row["date"])


def read_cache_rows(cache_path: str | Path | None = None, today: date | None = None, warnings: list[str] | None = None, *, strict: bool = False) -> list[dict[str, Any]]:
    """Public cache-only API; does not request the network or write any files."""
    return read_reference_rows(cache_path, today or now_cn().date(), warnings, strict=strict)


def validate_quote(row: dict[str, Any], today: date | None = None) -> dict[str, Any]:
    """Public quote validation API, shared by the CLI and publication tooling."""
    return validate_record(row, today or now_cn().date())


def _money(text: str) -> Decimal:
    return _decimal(re.sub(r"[￥¥,\s]", "", text), "source price")


def _change_from_cell(cell: Any) -> tuple[float | None, float]:
    text = re.sub(r"\s+", "", cell.get_text()).replace("−", "-").replace("－", "-")
    match = re.fullmatch(r"(?:[↑↓]|涨|跌|上涨|下跌|上调|下调)?([+-]?\d+(?:\.\d+)?)(?:元(?:/吨)?)?", text)
    if text in {"持平", "平", "0", "0.00"}:
        return 0.0, 0.0
    if not match:
        raise ValueError("Unrecognized change amount")
    value = _decimal(match.group(1), "change amount")
    magnitude = float(abs(value))
    if match.group(1).startswith(("+", "-")):
        return float(value), magnitude
    hints = [text]
    for node in [cell, *cell.find_all(True)]:
        hints.extend([str(node.get("title", "")), str(node.get("aria-label", "")), " ".join(node.get("class", []))])
    semantics = " ".join(hints).lower()
    down = bool(re.search(r"下跌|下调|下降|↓|(?:^|[\s_-])(?:down|fall|falling|negative)(?:$|[\s_-])", semantics))
    up = bool(re.search(r"上涨|上调|上升|↑|(?:^|[\s_-])(?:up|rise|rising|positive)(?:$|[\s_-])", semantics))
    if down and up:
        raise ValueError("Conflicting change direction")
    if down:
        return -magnitude, magnitude
    if up:
        return magnitude, magnitude
    # Color names alone are deliberately insufficient to invent a direction.
    return None, magnitude


def parse_foshan_html(html: str, today: date, observed_at: str) -> list[dict[str, Any]]:
    """Parse same-row nanhai1 identity/date and verified price columns.

    An unsigned change remains unresolved until a verified cached observation
    corroborates it. This parser never infers the year from the current clock.
    """
    if not html.strip():
        raise ValueError("Empty HTTP response body")
    soup = BeautifulSoup(html, "lxml")
    found: dict[str, dict[str, Any]] = {}
    for table in soup.find_all("table"):
        rows = [row for row in table.find_all("tr") if row.find_parent("table") is table]
        columns: dict[str, int] | None = None
        for tr in rows:
            cells = tr.find_all(["td", "th"], recursive=False)
            labels = [re.sub(r"\s+", "", cell.get_text()) for cell in cells]
            aliases = {"平均价": "price", "均价": "price", "区间价": "range", "涨跌": "change", "日期": "date"}
            possible = {aliases[label]: index for index, label in enumerate(labels) if label in aliases}
            if set(possible) == {"price", "range", "change", "date"}:
                columns = possible
                continue
            if columns is None or len(cells) <= max(columns.values()):
                continue
            links = tr.find_all("a", href=True)
            product_links = [link for link in links if urlsplit(urljoin(HOME_URL, link["href"])).path.rstrip("/") == "/price/nanhai1"]
            if not product_links:
                continue
            for link in product_links:
                validate_source_url(urljoin(HOME_URL, link["href"]))
            if "无票" in "".join(labels) or any("/price/nanhai2" in link["href"] for link in links):
                raise ValueError("Tax-excluded or mixed market row cannot be used")
            if not any(re.sub(r"\s+", "", link.get_text()) in {"南海铝锭", "南海灵通", "南海灵通（含票）"} for link in product_links):
                raise ValueError("Unrecognized nanhai1 product label")
            dates: set[tuple[str, str]] = set()
            for link in links:
                absolute = urljoin(HOME_URL, link["href"])
                matched = re.fullmatch(r"/price/nanhai1/(\d{8})\.htm", urlsplit(absolute).path)
                if matched:
                    day = datetime.strptime(matched.group(1), "%Y%m%d").date()
                    validate_source_url(absolute, day)
                    dates.add((day.isoformat(), absolute))
            if len(dates) != 1:
                raise ValueError("Require one exact YYYYMMDD nanhai1 date link in the same row")
            quote_day, source_url = next(iter(dates))
            if date.fromisoformat(quote_day) > today:
                raise ValueError("Source quote date is in the future")
            range_text = re.sub(r"[￥¥,\s]", "", labels[columns["range"]])
            # The mobile and desktop separators coexist in the same public cell.
            # Collapse only this verified pair, never two prices or an arbitrary token.
            range_cell = cells[columns["range"]]
            separators = [range_cell.select_one("."+name) for name in
                          ("popular-range-spaced", "popular-range-tight")]
            if all(s and s.get_text(strip=True) == "~" for s in separators):
                range_text = range_text.replace("~~", "~", 1)
            interval = re.fullmatch(r"(\d+(?:\.\d+)?)[~～—–-](\d+(?:\.\d+)?)", range_text)
            if not interval:
                raise ValueError("Unrecognized source low/high interval")
            for node, attr, value in ((range_cell, "data-min", interval.group(1)),
                                      (range_cell, "data-max", interval.group(2)),
                                      (cells[columns["price"]], "data-avg", labels[columns["price"]])):
                if node.has_attr(attr) and _money(node[attr]) != _money(value):
                    raise ValueError("Price attribute conflicts with displayed quote")
            amount, magnitude = _change_from_cell(cells[columns["change"]])
            draft = {
                "date": quote_day, "price": float(_money(labels[columns["price"]])),
                "price_low": float(_decimal(interval.group(1), "price_low")),
                "price_high": float(_decimal(interval.group(2), "price_high")),
                "change_amount": amount, "tax_basis": "含票", "source": SOURCE_NAME,
                "source_url": source_url, "observed_at": observed_at,
            }
            checked = validate_record({**draft, "change_amount": amount if amount is not None else 0}, today)
            checked["change_amount"] = amount
            checked["_change_magnitude"] = magnitude
            previous = found.get(quote_day)
            if previous:
                if any(previous[key] != checked[key] for key in ("price", "price_low", "price_high", "_change_magnitude")):
                    raise ValueError("Duplicate tables disagree on the same quote date")
                if previous["change_amount"] is not None and amount is not None and previous["change_amount"] != amount:
                    raise ValueError("Duplicate tables disagree on change direction")
                if amount is None:
                    continue
            found[quote_day] = checked
    if not found:
        raise ValueError("No verified nanhai1 tax-included price row found")
    return sorted(found.values(), key=lambda row: row["date"])


def fetch_public_html() -> str:
    """Ordinary HTTPS only: no login, paid routes, challenge solving, or TLS bypass."""
    with requests.Session() as session:
        for attempt in range(2):
            try:
                response = session.get(HOME_URL, headers={"User-Agent": "CommodityMonitor/1.0 (public market reference)"}, timeout=20)
                response.raise_for_status()
                response.encoding = "utf-8"
                if not response.text.strip():
                    raise ValueError("Empty HTTP response body")
                return response.text
            except requests.HTTPError as exc:
                status = exc.response.status_code if exc.response is not None else None
                if status in {401, 403, 407, 429} or attempt == 1:
                    raise
            except (requests.RequestException, ValueError):
                if attempt == 1:
                    raise
            time.sleep(1)
    raise ValueError("Public source request failed")


def collect_foshan_rows(cache_path: str | Path | None, today: date, warnings: list[str]) -> list[dict[str, Any]]:
    cached = read_reference_rows(cache_path, today, warnings)
    by_day = {row["date"]: row for row in cached}
    try:
        online = parse_foshan_html(fetch_public_html(), today, now_cn().isoformat())
        for row in online:
            magnitude = row.pop("_change_magnitude")
            previous = by_day.get(row["date"])
            if previous and any(previous[key] != row[key] for key in ("price", "price_low", "price_high")):
                raise ValueError("Direct same-day quote conflicts with the web-verified public reference")
            if row["change_amount"] is None:
                if previous and previous["change_amount"] is not None and abs(previous["change_amount"]) == magnitude:
                    row["change_amount"] = previous["change_amount"]
                    _warn(warnings, "佛山铝价直连已核对价格区间，涨跌方向沿用同日网页核验记录。")
                else:
                    older = [known for known in by_day.values() if known["date"] < row["date"]]
                    prior = max(older, key=lambda known: known["date"]) if older else None
                    difference = row["price"] - prior["price"] if prior else None
                    if difference is None or not math.isclose(abs(difference), magnitude, abs_tol=0.01):
                        raise ValueError("Unsigned change direction lacks a matching verified prior quote")
                    row["change_amount"] = difference
                    _warn(warnings, "佛山铝价涨跌方向由同品种前次已核验均价差与源站幅度共同校验。")
            by_day[row["date"]] = validate_record(row, today)
    except (requests.RequestException, ValueError, TypeError) as exc:
        print(f"Foshan public source diagnostic: {type(exc).__name__}: {exc}", file=sys.stderr)
        detail = "佛山铝价网站内容核验未通过。" if isinstance(exc, (ValueError, TypeError)) else "佛山铝价网站直连暂不可用。"
        if cached:
            last = cached[-1]
            detail += f"沿用已核验公开参考，最近真实交易日{last['date']}，网页核验时间{last['observed_at']}；这不代表本站直连刷新成功。"
        else:
            detail += "当前没有可用的已核验公开参考，未生成价格。"
        _warn(warnings, detail)
        return cached
    return sorted(by_day.values(), key=lambda row: row["date"])


def record_reference(row: dict[str, Any], cache_path: str | Path | None = None, *, today: date | None = None) -> dict[str, Any]:
    current = now_cn()
    checked = validate_record(row, today or current.date())
    path = resolve_cache_path(cache_path)
    existing = read_reference_rows(path, today or current.date(), strict=True)
    by_day = {item["date"]: item for item in existing}
    before = by_day.get(checked["date"])
    by_day[checked["date"]] = checked
    path.parent.mkdir(parents=True, exist_ok=True)
    backup: Path | None = None
    if path.exists():
        directory = path.parent / "backups"
        directory.mkdir(exist_ok=True)
        backup = directory / f"{path.stem}.{current.strftime('%Y%m%dT%H%M%S.%f%z')}.csv"
        suffix = 1
        while backup.exists():
            backup = directory / f"{path.stem}.{current.strftime('%Y%m%dT%H%M%S.%f%z')}.{suffix}.csv"
            suffix += 1
        shutil.copy2(path, backup)
    temporary: Path | None = None
    try:
        with tempfile.NamedTemporaryFile(mode="w", encoding="utf-8-sig", newline="", dir=path.parent, prefix=f".{path.name}.", suffix=".tmp", delete=False) as stream:
            temporary = Path(stream.name)
            writer = csv.DictWriter(stream, fieldnames=FIELDS)
            writer.writeheader()
            writer.writerows(by_day[key] for key in sorted(by_day))
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(temporary, path)
        temporary = None
        event = {
            "recorded_at": current.isoformat(), "action": "update" if before else "insert",
            "before": before, "after": checked, "backup": str(backup) if backup else None,
            "csv_sha256": hashlib.sha256(path.read_bytes()).hexdigest(),
        }
        with path.with_suffix(".audit.jsonl").open("a", encoding="utf-8") as stream:
            stream.write(json.dumps(event, ensure_ascii=False) + "\n")
    finally:
        if temporary is not None and temporary.exists():
            temporary.unlink()
    return {"path": str(path), "date": checked["date"], "rows": len(by_day), "backup": str(backup) if backup else None}


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Record a web-verified public Nanhai tax-included aluminum quote")
    parser.add_argument("--record", action="store_true", required=True)
    parser.add_argument("--date", required=True)
    parser.add_argument("--price", required=True)
    parser.add_argument("--low", required=True)
    parser.add_argument("--high", required=True)
    parser.add_argument("--change", default=None, help="Signed yuan/ton change; omit when direction has not been verified")
    parser.add_argument("--source-url", required=True)
    parser.add_argument("--observed-at", required=True)
    parser.add_argument("--cache-path", default=None)
    args = parser.parse_args(argv)
    row = {"date": args.date, "price": args.price, "price_low": args.low, "price_high": args.high,
           "change_amount": args.change, "tax_basis": "含票", "source": SOURCE_NAME,
           "source_url": args.source_url, "observed_at": args.observed_at}
    try:
        result = record_reference(row, args.cache_path)
    except (ValueError, OSError, csv.Error) as exc:
        print(f"Public reference rejected: {exc}", file=sys.stderr)
        return 2
    print(json.dumps(result, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
