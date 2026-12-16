"""Canonical public observations. No file in the source export area is writable here."""
from __future__ import annotations

import csv
import hashlib
import json
import math
import os
import re
import tempfile
from collections import Counter, defaultdict
from datetime import date, timedelta
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
LEDGER = ROOT / "data/derived/market_ledger.csv"
SEED = ROOT / "data/public_references/market_history_seed.csv"
PRIORITY = {"akshare_basis": 1, "sunsirs_vane": 2, "lvdingjia_nanhai": 3}
SEED_FIELDS = ("date", "material_id", "price", "unit", "provider", "dominant_contract_price")
SENSITIVE_KEYS = {"supplier", "supplier_name", "supplier_code", "unit_price", "bom_price",
                  "purchase_order_no", "manual_price", "inbound_qty", "material_code", "supplier_quote"}
QUALITY_VERSION = 2


def atomic_text(path, content, encoding="utf-8"):
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = None
    try:
        with tempfile.NamedTemporaryFile("w", encoding=encoding, newline="", dir=path.parent,
                                         prefix=path.name+".", delete=False) as f:
            tmp = Path(f.name)
            f.write(content)
        os.replace(tmp, path)
    finally:
        if tmp is not None:
            tmp.unlink(missing_ok=True)


def records(path):
    if path.is_file():
        with path.open(encoding="utf-8-sig", newline="") as f:
            yield from csv.DictReader(f)


def number(v):
    if v is None or v == "":
        return None
    n = float(v)
    if not math.isfinite(n):
        raise ValueError("Nonfinite price field")
    return n


def resolve(config, sources, today):
    """One explicit winner per benchmark/day. Never trust or merge incoming derived rows."""
    by_id = {m['id']:m for m in config["materials"]}
    chosen = {}
    rejected = Counter()
    for rows in sources:
        for r in rows:
            k, provider = r.get("material_id"), r.get("provider")
            m = by_id.get(k)
            if provider == "derived_from":
                continue
            if not m or provider not in PRIORITY or m["provider"] == "derived_from":
                rejected['excluded_source'] += 1
                continue
            valid = {m["provider"]}
            if m.get("sunsirs_url"):
                valid.add("sunsirs_vane")
            if provider not in valid or r.get("unit") != m.get("unit", "元/吨"):
                rejected['basis_mismatch'] += 1
                continue
            try:
                dt = date.fromisoformat(r["date"])
                if dt > today or (r.get("source_date") or r["date"]) != dt.isoformat():
                    raise ValueError("Date")
                price = number(r["price"])
                if not price or price <= 0:
                    raise ValueError("Price")
                canonical = dict(date=dt.isoformat(), material_id=k, material_name=m["name"],
                                 category=m["category"], price=price, unit=m.get("unit","元/吨"),
                                 symbol=m.get("symbol","") if provider=="akshare_basis" else "",
                                 provider=provider, source_date=dt.isoformat(), notes=m.get("notes",""))
                if provider=="lvdingjia_nanhai":
                    from foshan_aluminum import validate_quote
                    fields = {f:r.get(f) for f in ("date","price","price_low","price_high","change_amount",
                                                  "source","tax_basis","source_url","observed_at")}
                    canonical.update(validate_quote(fields,today=today))
                else:
                    canonical["source"] = ("生意社基准价" if provider=="sunsirs_vane" else
                        ("生意社现货与期货（同口径直连补充）" if r.get("source")=="生意社现货与期货（同口径直连补充）" else "AKShare/生意社现货与期货"))
                    for f in ("daily_change_pct", "near_contract_price", "dominant_contract_price", "dom_basis_rate"):
                        canonical[f]=number(r.get(f))
            except (KeyError, TypeError, ValueError, OverflowError):
                rejected['invalid_record'] += 1
                continue
            key = (k, dt)
            old = chosen.get(key)
            if old and PRIORITY[old["provider"]] > PRIORITY[provider]:
                continue
            if old and provider == "lvdingjia_nanhai" and old["observed_at"] > canonical["observed_at"]:
                continue
            chosen[key] = canonical
    return [chosen[k] for k in sorted(chosen)],dict(rejected)


def history_keys(payload, since=""):
    return {(r["material_id"],r["date"]) for r in payload.get("history",[]) if r["date"]>=since}


def lost_history(previous, candidate):
    issues=[]
    if previous.get("quality_version",0)>candidate.get("quality_version",0):
        issues.append("quality_version")
    start=candidate.get("summary",{}).get("history_start_date","")
    stamp=(candidate.get("generated_at") or candidate.get("latest_trade_date") or "")[:10]
    if stamp:
        limit=(date.fromisoformat(stamp)-timedelta(days=180)).isoformat()
        start=min(start or limit,limit)
    missing=history_keys(previous,start)-history_keys(candidate,start)
    if missing:
        issues.append(f"missing_history={len(missing)} ({sorted(missing)[:3]})")
    return issues


def assert_public_payload(payload):
    def walk(o):
        if isinstance(o,dict):
            if SENSITIVE_KEYS.intersection(o) or o.get("provider")=="manual":
                raise ValueError("Private record in public payload")
            for v in o.values():
                walk(v)
        elif isinstance(o,list):
            for v in o:
                walk(v)
        elif isinstance(o,str) and re.search(r"(?i)(?:data[/\\]internal[/\\]|runtime[/\\]internal[/\\]|\.private[/\\]|internal-quotes\.js|EZ\d{2}-\d{5}\b)",o):
            raise ValueError("Private content in public payload")
    walk(payload)
    if payload.get("quality_version",0)<QUALITY_VERSION:
        return
    for row in [*payload.get('latest',[]),*payload.get('history',[])]:
        if row.get('provider') and row["provider"] not in {*PRIORITY,"derived_from"}:
            raise ValueError("Unknown provider in public data")
    config=json.loads((ROOT/'config/materials.json').read_text(encoding='utf-8-sig'))
    validate_history(payload,config)


def validate_history(payload,config):
    if payload.get('history_digest') != digest(payload['history']):
        raise ValueError("Public history digest mismatch")
    spec={m['id']:m for m in config['materials'] if m['provider']!='manual'}
    hist={}
    last={}
    latest={r["material_id"]:r for r in payload['latest']}
    if set(latest)-set(spec) or {k for k,m in spec.items() if m.get('required_for_publication',True)}-set(latest):
        raise ValueError('Public material membership mismatch')
    if len(latest)!=len(payload['latest']):
        raise ValueError('Duplicate public material')
    cutoff=date.fromisoformat(payload['generated_at'][:10])
    for r in payload['history']:
        k,t=r['material_id'],r['date']
        m=spec.get(k)
        if not m or (k,t) in hist or r['unit']!=m.get('unit','元/吨') or date.fromisoformat(t)>cutoff:
            raise ValueError(f"Invalid public history key/unit {k} {t}")
        allowed={m["provider"]} | ({"sunsirs_vane"} if m.get("sunsirs_url") else set())
        if r['provider'] not in allowed or r.get('source_date')!=t or (number(r['price']) or 0)<=0:
            raise ValueError(f"Invalid public quote {k} {t}")
        if k=="foshan_aluminum":
            from foshan_aluminum import validate_quote
            validate_quote(r,today=cutoff)
        hist[k,t]=r["price"]
        last[k]=max(last.get(k,""),t)
    for k,m in spec.items():
        parent=m.get('source_material_id')
        if parent:
            if {t:v for (i,t),v in hist.items() if i==k}!={t:v for (i,t),v in hist.items() if i==parent}:
                raise ValueError(f"Proxy drift {k}")
    for k,r in latest.items():
        if last.get(k)!=r['date'] or hist.get((k,r["date"]))!=r['price'] or r['unit']!=spec[k].get('unit','元/吨'):
            raise ValueError(f"Latest/history mismatch {k}")
        for key in ('1d','7d','30d','90d'):
            value=r.get('change_'+key)
            bt=r['base_dates'].get(key)
            target=date.fromisoformat(r['date'])-timedelta(days=int(key[:-1]))
            allowed=[(target-timedelta(days=n)).isoformat() for n in range(4)]
            expected=next((t for t in allowed if (k,t) in hist),None)
            if (bt and bt not in allowed) or (expected and bt!=expected):
                raise ValueError(f"Wrong comparison date {k}/{key}")
            if not bt:
                if value is not None:raise ValueError(f"Missing base {k}/{key}")
                continue
            price=r['base_prices'][key]
            if not price or bt>=r["date"] or value is None or abs((r['price']/price-1)*100-value)>.0051:
                raise ValueError(f"Invalid return {k}/{key}")
            if bt>=payload["summary"]["history_start_date"] and hist.get((k,bt))!=price:
                raise ValueError(f"Unverified base {k}/{key}")


def digest(rows):
    keys=sorted((r["material_id"],r["date"],r["price"],r["unit"],r["provider"]) for r in rows)
    return hashlib.sha256(json.dumps(keys,ensure_ascii=False).encode()).hexdigest()
