from __future__ import annotations

import json
import re
import shutil
from datetime import date, datetime
from pathlib import Path


ROOT = Path(__file__).resolve().parents[1]
DASHBOARD = ROOT / "dashboard"
PUBLIC = ROOT / "public"
LOADER_START = "<!-- runtime-loader:start -->"
LOADER_END = "<!-- runtime-loader:end -->"


def copy_file(source: Path, target: Path) -> None:
    target.parent.mkdir(parents=True, exist_ok=True)
    shutil.copy2(source, target)


def runtime_loader(app_script: str, asset_version: str, *, include_internal_quotes: bool = False) -> str:
    next_loader = f'loadScript("./{app_script}?v={asset_version}&ts=" + stamp);'
    if include_internal_quotes:
        next_loader = (
            'loadScript("./internal-quotes.js?ts=" + stamp, function () {\n'
            f'            loadScript("./{app_script}?v={asset_version}&ts=" + stamp);\n'
            '          }, { "data-local-only": "true" });'
        )

    return f"""    {LOADER_START}
    <script>
      (function () {{
        var stamp = new Date().toISOString().replace(/[-:TZ.]/g, "").slice(0, 14);
        var PUBLIC_DATA_URL = "https://chefkang.github.io/commodity-monitor/data.js";
        var PUBLIC_HOST_RE = /(^|\\.)chefkang\\.github\\.io$/i;
        var PUBLIC_LAG_TOLERANCE_MS = 3 * 60 * 1000;

        function loadScript(src, onload, attrs, onerror) {{
          var script = document.createElement("script");
          script.src = src;
          script.async = false;
          if (attrs) {{
            Object.keys(attrs).forEach(function (key) {{
              script.setAttribute(key, attrs[key]);
            }});
          }}
          var finished = false;
          var complete = function (ok) {{
            if (finished) return;
            finished = true;
            clearTimeout(timer);
            if (ok) {{
              if (onload) onload();
            }} else {{
              script.remove();
              if (onerror) onerror();
            }}
          }};
          var timer = onerror
            ? setTimeout(function () {{ complete(false); }}, 4500)
            : null;
          script.onload = function () {{ complete(true); }};
          script.onerror = function () {{ complete(false); }};
          document.body.appendChild(script);
        }}

        function parseGeneratedAtMs(payload) {{
          var value = payload && payload.generated_at ? Date.parse(payload.generated_at) : NaN;
          return Number.isFinite(value) ? value : null;
        }}

        function latestCount(payload) {{
          return payload && Array.isArray(payload.latest) ? payload.latest.length : 0;
        }}

        function shouldCheckPublicData() {{
          var protocol = String(window.location.protocol || "").toLowerCase();
          var hostname = String(window.location.hostname || "").toLowerCase();
          if (protocol === "file:") {{
            return true;
          }}
          if (!hostname) {{
            return true;
          }}
          return !PUBLIC_HOST_RE.test(hostname);
        }}

        function shouldPreferCandidate(basePayload, candidatePayload) {{
          // Compare real per-material trade dates before page generation time.
          // A later rebuild must never replace known prices with older history.
          function datedRows(payload) {{
            var dates = Object.create(null);
            var rows = payload && Array.isArray(payload.latest) ? payload.latest : [];
            rows.forEach(function (row) {{
              if (!row || !row.material_id || row.provider === "manual") return;
              var date = String(row.date || "");
              if (!/^\\d{{4}}-\\d{{2}}-\\d{{2}}$/.test(date)) return;
              var parsed = Date.parse(date + "T00:00:00Z");
              if (!Number.isFinite(parsed) || new Date(parsed).toISOString().slice(0, 10) !== date) return;
              if (row.price === null || row.price === undefined || !Number.isFinite(Number(row.price)) || Number(row.price) <= 0) return;
              dates[row.material_id] = date;
            }});
            return dates;
          }}
          var baseDates = datedRows(basePayload);
          var candidateDates = datedRows(candidatePayload);
          var ids = Object.keys(baseDates);
          var hasNewerDate = false;
          for (var i = 0; i < ids.length; i++) {{
            var id = ids[i];
            if (!candidateDates[id] || candidateDates[id] < baseDates[id]) return false;
            if (candidateDates[id] > baseDates[id]) hasNewerDate = true;
          }}
          // Only trim dates outside the moving window. A rebuild with a few
          // recent rows must not win over a complete price history.
          if (Number(basePayload?.quality_version || 0) > Number(candidatePayload?.quality_version || 0)) return false;
          var original = Array.isArray(basePayload?.history) ? basePayload.history : [];
          if (original.length) {{
            var incoming = Array.isArray(candidatePayload?.history) ? candidatePayload.history : [];
            var last = Object.values(candidateDates).sort().pop();
            if (!incoming.length || !last) return false;
            var built = parseGeneratedAtMs(candidatePayload);
            var anchor = built === null ? last : new Date(built + 8 * 3600000).toISOString().slice(0, 10);
            var cutoff = new Date(Date.parse(anchor + "T00:00:00Z") - 180 * 86400000).toISOString().slice(0, 10);
            var declared = candidatePayload.summary?.history_start_date;
            if (declared && declared < cutoff) cutoff = declared;
            var observed = new Set();
            incoming.forEach(function (row) {{
              if (row && row.material_id && row.date && row.provider !== "manual" &&
                  Number.isFinite(Number(row.price)) && Number(row.price) > 0)
                observed.add(row.material_id + ":" + row.date);
            }});
            if (original.some(function (row) {{
              return row && row.material_id && row.provider !== "manual" && row.date >= cutoff &&
                Number(row.price) > 0 && !observed.has(row.material_id + ":" + row.date);
            }})) return false;
          }}
          if (hasNewerDate || (!ids.length && Object.keys(candidateDates).length)) return true;
          var baseGeneratedAt = parseGeneratedAtMs(basePayload);
          var candidateGeneratedAt = parseGeneratedAtMs(candidatePayload);
          if (candidateGeneratedAt !== null && baseGeneratedAt === null) return true;
          if (candidateGeneratedAt !== null && baseGeneratedAt !== null &&
              candidateGeneratedAt > baseGeneratedAt + PUBLIC_LAG_TOLERANCE_MS) return true;
          if (latestCount(candidatePayload) !== latestCount(basePayload)) {{
            if (candidateGeneratedAt === null) return baseGeneratedAt === null;
            return baseGeneratedAt === null || candidateGeneratedAt >= baseGeneratedAt;
          }}
          return false;
        }}

        function ensurePreferredDataSource(continueLoad) {{
          var localPayload = window.COMMODITY_MONITOR_DATA || {{}};
          var checkPublicData = shouldCheckPublicData();

          window.COMMODITY_MONITOR_RUNTIME = {{
            check_public_data: checkPublicData,
            public_data_url: PUBLIC_DATA_URL,
            public_lag_tolerance_ms: PUBLIC_LAG_TOLERANCE_MS,
            data_source: checkPublicData ? "local" : "public",
            data_source_label: checkPublicData ? "本地副本" : "公网实时结果",
            data_source_reason: ""
          }};

          if (!checkPublicData) {{
            continueLoad();
            return;
          }}

          loadScript(PUBLIC_DATA_URL + "?ts=" + stamp, function () {{
            var publicPayload = window.COMMODITY_MONITOR_DATA || {{}};
            if (shouldPreferCandidate(localPayload, publicPayload)) {{
              window.COMMODITY_MONITOR_RUNTIME.data_source = "public";
              window.COMMODITY_MONITOR_RUNTIME.data_source_label = "公网同步结果";
              window.COMMODITY_MONITOR_RUNTIME.data_source_reason = "当前页面自动优先使用比本地副本更新的公网结果。";
            }} else {{
              window.COMMODITY_MONITOR_DATA = localPayload;
            }}
            continueLoad();
          }}, null, function () {{
            window.COMMODITY_MONITOR_DATA = localPayload;
            continueLoad();
          }});
        }}

        loadScript("./data.js?ts=" + stamp, function () {{
          ensurePreferredDataSource(function () {{
            {next_loader}
          }});
        }});
      }})();
    </script>
    {LOADER_END}"""


def replace_loader(html: str, loader: str) -> str:
    start = html.find(LOADER_START)
    end = html.find(LOADER_END)
    if start == -1 or end == -1 or end < start:
        raise ValueError("runtime loader markers not found")
    end += len(LOADER_END)
    return html[:start] + loader + html[end:]


def version_stylesheet(html: str, filename: str, asset_version: str) -> str:
    return re.sub(
        rf"""href=(["'])\./{re.escape(filename)}(?:\?[^"']*)?\1""",
        lambda match: f"href={match[1]}./{filename}?v={asset_version}{match[1]}",
        html,
    )


def verified_data() -> tuple[bytes, dict]:
    """Check the exact bytes that will be deployed, before changing the last good build."""
    try:
        from market_quality import QUALITY_VERSION, assert_public_payload
    except ModuleNotFoundError:
        from scripts.market_quality import QUALITY_VERSION, assert_public_payload

    raw = (DASHBOARD / "data.js").read_bytes()
    match = re.fullmatch(
        r"\s*window\.COMMODITY_MONITOR_DATA\s*=\s*(\{.*\})\s*;?\s*",
        raw.decode("utf-8-sig"), re.S,
    )
    if not match:
        raise ValueError("Unexpected public data script")
    payload = json.loads(match.group(1))
    if not isinstance(payload.get("latest"), list):
        raise ValueError("Missing public latest rows")
    assert_public_payload(payload)
    if payload != {"latest": []} and payload.get("quality_version", 0) < QUALITY_VERSION:
        raise ValueError("Regenerate market data before building the public site")
    return raw, payload


def verified_briefs(payload: dict) -> dict[str, bytes]:
    """A date in a filename proves nothing about the body or its provenance."""
    if not payload["latest"]:
        # Allow only heading-only templates in an empty preview. Never pass a body through.
        templates = {}
        for path in (ROOT / "briefs").glob("????-??-??.md"):
            if not re.fullmatch(r"\d{4}-\d{2}-\d{2}\.md", path.name) or path.is_symlink():
                continue
            raw = path.read_bytes()
            if re.fullmatch(rb"# (?:[a-zA-Z]{1,16} )?public daily brief(?:\r?\n)?", raw):
                templates[path.name] = raw
        return templates

    # Derive the brief exclusively from the checked structured public observations.
    # Past local reports and free-form procurement notes remain private, untouched.
    from commodity_monitor import make_brief, render_brief_markdown

    day = date.fromisoformat(payload["summary"]["as_of_date"]).isoformat()
    brief = make_brief({}, payload["latest"], payload["summary"], payload.get("news", []))
    return {day + ".md": render_brief_markdown(brief).encode("utf-8")}


def main() -> int:
    raw_data, payload = verified_data()
    public_briefs = verified_briefs(payload)
    PUBLIC.mkdir(parents=True, exist_ok=True)
    briefs_public = PUBLIC / "briefs"
    if briefs_public.resolve() != PUBLIC.resolve() / "briefs" or briefs_public.resolve() == (ROOT / "briefs").resolve():
        raise ValueError("Public briefs must use their own output directory")
    briefs_public.mkdir(parents=True, exist_ok=True)

    (PUBLIC / "data.js").write_bytes(raw_data)
    for filename in ["report.css", "report.js", "styles.css", "app.js"]:
        copy_file(DASHBOARD / filename, PUBLIC / filename)

    assets = DASHBOARD / "assets"
    if assets.exists():
        shutil.copytree(assets, PUBLIC / "assets", dirs_exist_ok=True)

    asset_version = datetime.now().strftime("%Y%m%d%H%M%S")

    report_html = (DASHBOARD / "report.html").read_text(encoding="utf-8")
    report_html = report_html.replace('href="./index.html"', 'href="./trend.html"')
    report_html = version_stylesheet(report_html, "styles.css", asset_version)
    report_html = version_stylesheet(report_html, "report.css", asset_version)
    report_html = replace_loader(report_html, runtime_loader("report.js", asset_version))
    (PUBLIC / "index.html").write_text(report_html, encoding="utf-8")

    trend_html = (DASHBOARD / "index.html").read_text(encoding="utf-8")
    trend_html = trend_html.replace('href="./report.html"', 'href="./index.html"')
    trend_html = version_stylesheet(trend_html, "styles.css", asset_version)
    trend_html = replace_loader(
        trend_html,
        runtime_loader("app.js", asset_version, include_internal_quotes=False),
    )
    (PUBLIC / "trend.html").write_text(trend_html, encoding="utf-8")

    for existing in briefs_public.glob("*.md"):
        if existing.is_symlink() or existing.name not in public_briefs:
            existing.unlink(missing_ok=True)
    for name, contents in public_briefs.items():
        (briefs_public / name).write_bytes(contents)

    readme = f"""# 大宗商品价格日报在线版

这个目录由自动化流程生成，可直接发布到 GitHub Pages、Cloudflare Pages、Vercel 或任意静态网站服务器。

入口文件：
- `index.html`: 汇报式日报
- `trend.html`: 完整趋势看板

生成时间：{datetime.now().strftime("%Y-%m-%d %H:%M:%S")}
"""
    (PUBLIC / "README.md").write_text(readme, encoding="utf-8")

    headers = """/*
  Cache-Control: public, max-age=300
/data.js
  Cache-Control: public, max-age=300
/*.css
  Cache-Control: public, max-age=86400
/*.js
  Cache-Control: public, max-age=86400
"""
    (PUBLIC / "_headers").write_text(headers, encoding="utf-8")
    print(f"Built public site: {PUBLIC}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
