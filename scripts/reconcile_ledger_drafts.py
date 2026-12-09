#!/usr/bin/env python3
"""把日级台账的成稿侧字段，按「合并后的当天 metadata」重算一遍。

为什么需要（2026-12-09）：
  成稿侧快照在 publish 那一刻取，而 metadata 的跨批合并发生在之后的回写步骤。
  于是 ``counts.drafts`` 永远停在最后一批的瞬时值（12-03 记 1 篇、实际 5 篇），
  ``lost_upstream`` 变成 -4 这种负数，验收 I2「成稿 ≥ 台账记录」连续 5 天判红。

  判据没错，数据源时点错了。修法是**合并后重算派生量**，不是放宽阈值。
  records 一条不动 —— 那是发布事实，不是派生量。

用法：
  python3 scripts/reconcile_ledger_drafts.py                    # 近 7 天
  python3 scripts/reconcile_ledger_drafts.py --days 14
  python3 scripts/reconcile_ledger_drafts.py --date 2026-12-03
  python3 scripts/reconcile_ledger_drafts.py --dry-run          # 只看差异
"""
from __future__ import annotations

import argparse
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

import publisher  # noqa: E402  （台账聚合唯一实现，这里只做批量调度）

CST = timezone(timedelta(hours=8))


def _days_back(n: int) -> list[str]:
    today = datetime.now(CST).date()
    return [(today - timedelta(days=i)).strftime("%Y-%m-%d") for i in range(n)]


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description="重算日级台账的成稿侧字段")
    ap.add_argument("--date", help="单日（YYYY-MM-DD，CST）")
    ap.add_argument("--days", type=int, default=7, help="近 N 天（默认 7）")
    ap.add_argument("--dry-run", action="store_true", help="只打印差异，不写盘")
    args = ap.parse_args(argv)

    dates = [args.date] if args.date else _days_back(args.days)
    changed = skipped = 0
    for d in dates:
        p = publisher.AUDIT_DIR / f"publish_ledger_{d}.json"
        if not p.exists():
            continue
        if args.dry_run:
            # dry-run 也得走同一算法：先算再比，比较完把文件还原
            raw = p.read_text(encoding="utf-8")
            rep = publisher.reconcile_day_drafts(d)
            p.write_text(raw, encoding="utf-8")
        else:
            rep = publisher.reconcile_day_drafts(d)
        if not rep.get("ok"):
            print(f"⚠️ {d}: {rep.get('reason')}")
            skipped += 1
            continue
        if rep.get("changed"):
            changed += 1
            print(f"🔧 {d}: 成稿 {rep.get('drafts_before')} → {rep.get('drafts_after')} 篇"
                  f"（台账记录 {rep.get('total')} 条，lost_upstream {rep.get('lost_upstream')}）")
        else:
            skipped += 1
            print(f"✅ {d}: 成稿 {rep.get('drafts_after')} 篇，与台账记录口径一致")

    print(f"\n汇总：重算 {changed} 天，无需改动 {skipped} 天"
          f"{'（dry-run 未写盘）' if args.dry_run else ''}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
