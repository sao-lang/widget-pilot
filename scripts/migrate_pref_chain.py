"""记忆链 per-user 一次性迁移脚本（ADR-025 §1.3-A 部署注记）。

旧全局链（单 genesis 锚）→ per-user 链（锚 = sha256(wp:pref-chain:{user_id})）。
用法：
    DATABASE_URL=postgresql://... python scripts/migrate_pref_chain.py
幂等：已是 per-user 链时输出 0 行改写。迁移后 verify_event_chain() 必须为 True。
"""

from __future__ import annotations

import os
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))


def main() -> int:
    dsn = os.environ.get("DATABASE_URL", "")
    if not dsn:
        print("DATABASE_URL env required", file=sys.stderr)
        return 2
    from services.orchestrator.memory.pg_stores import PgPreferenceStore

    store = PgPreferenceStore(dsn)
    rewritten = store.rebuild_chain_per_user()
    ok = store.verify_event_chain()
    print(f"rewritten={rewritten} verify_chain={'OK' if ok else 'BROKEN'}")
    return 0 if ok else 1


if __name__ == "__main__":
    raise SystemExit(main())
