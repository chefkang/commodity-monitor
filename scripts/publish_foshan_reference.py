"""Publish only verified public Nanhai tax-included reference records."""
from __future__ import annotations

import argparse
from datetime import datetime
import json
from pathlib import Path
import subprocess
import tempfile

from foshan_aluminum import read_cache_rows, record_reference


ROOT = Path(__file__).resolve().parents[1]
REFERENCE = Path("data/public_references/foshan_aluminum.csv")
ALLOWED_REMOTE = {"https://github.com/chefkang/commodity-monitor.git", "git@github.com:chefkang/commodity-monitor.git"}


def run(command: list[str], cwd: Path) -> str:
    result = subprocess.run(command, cwd=cwd, capture_output=True, text=True, encoding="utf-8", errors="replace", check=True)
    return result.stdout.strip()


def merge_records(local: list[dict], remote: list[dict]) -> list[dict]:
    """Preserve every date and prefer the later source verification per date."""
    rows = {row["date"]: row for row in remote}
    for row in local:
        previous = rows.get(row["date"])
        quote_fields = ("date", "price", "price_low", "price_high", "change_amount", "tax_basis")
        if previous and all(previous.get(key) == row.get(key) for key in quote_fields):
            continue  # A routine recheck alone must not create another deployment.
        if previous and datetime.fromisoformat(previous["observed_at"]) >= datetime.fromisoformat(row["observed_at"]):
            continue
        rows[row["date"]] = row
    return [rows[key] for key in sorted(rows)]


def dispatch_pending(worktree: Path, marker: Path) -> bool:
    """A successful push with a failed dispatch must remain retryable."""
    if not marker.exists():
        return False
    gh = ROOT / "tools/gh/bin/gh.exe"
    dispatched = run([str(gh), "workflow", "run", "daily-pages.yml", "--repo", "chefkang/commodity-monitor", "--ref", "main"], worktree)
    marker.unlink()  # Only remove after GitHub accepted the dispatch.
    print("Submitted pending public reference deployment. " + dispatched)
    return True


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--publish", action="store_true", help="Commit the public reference CSV only, then run the existing Pages workflow")
    args = parser.parse_args()
    local = read_cache_rows(ROOT / REFERENCE, strict=True)
    if not local:
        raise ValueError("No verified public reference records to publish")
    if not args.publish:
        print(json.dumps({"mode": "validation-only", "records": len(local), "latest_date": max(row["date"] for row in local), "only_publishable_path": REFERENCE.as_posix()}, ensure_ascii=False))
        return 0
    remote_url = run(["git", "remote", "get-url", "origin"], ROOT)
    if remote_url not in ALLOWED_REMOTE:
        raise ValueError("Unexpected repository origin; refusing to publish")
    pending = ROOT / "runtime/foshan-reference-publish-pending.json"
    run(["git", "fetch", "origin", "main"], ROOT)
    output_root = (ROOT / "outputs").resolve()
    output_root.mkdir(exist_ok=True)
    worktree = Path(tempfile.mkdtemp(prefix="foshan-reference-publish-", dir=output_root)).resolve()
    if worktree.parent != output_root or not worktree.name.startswith("foshan-reference-publish-"):
        raise ValueError("Worktree escaped the owned output directory")
    completed = False
    try:
        run(["git", "worktree", "add", "--detach", str(worktree), "origin/main"], ROOT)
        destination = worktree / REFERENCE
        previous = read_cache_rows(destination, strict=True) if destination.exists() else []
        for row in merge_records(local, previous):
            record_reference(row, destination)
        if not run(["git", "status", "--porcelain", "--", REFERENCE.as_posix()], worktree):
            if not dispatch_pending(worktree, pending):
                print("Public reference is already synchronized; no commit or workflow dispatched.")
            completed = True
            return 0
        run(["git", "add", "--", REFERENCE.as_posix()], worktree)
        staged = run(["git", "diff", "--cached", "--name-only"], worktree).splitlines()
        if staged != [REFERENCE.as_posix()]:
            raise ValueError("Publication contains a file outside the public reference allowlist")
        run(["git", "commit", "-m", "Update verified Nanhai tax-included aluminum reference"], worktree)
        run(["git", "push", "origin", "HEAD:main"], worktree)
        pending.parent.mkdir(exist_ok=True)
        pending.write_text(json.dumps({"commit": run(["git", "rev-parse", "HEAD"], worktree), "public_path": REFERENCE.as_posix()}), encoding="utf-8")
        dispatch_pending(worktree, pending)
        print("Published verified public reference CSV.")
        completed = True
        return 0
    finally:
        # A failed attempt is retained for diagnosis; never reset the user's checkout.
        if completed:
            resolved = worktree.resolve()
            if resolved.parent != output_root or not resolved.name.startswith("foshan-reference-publish-"):
                raise ValueError("Refusing cleanup outside the owned output directory")
            run(["git", "worktree", "remove", "--force", str(resolved)], ROOT)


if __name__ == "__main__":
    raise SystemExit(main())
