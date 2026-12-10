"""把同步收件箱（dd/sync_inbox.db）里已有的通行/考勤事件回填进记录表。

幂等：同 设备+姓名+时间 已存在则跳过，重复执行不会产生重复行。
用法： python scripts/backfill_sync_records.py [--dry-run]
"""
import argparse
import json
import os
import sqlite3
import sys

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)

import web_admin.app as appmod  # noqa: E402


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument('--dry-run', action='store_true')
    args = ap.parse_args()

    inbox = os.path.join(ROOT, 'dd', 'sync_inbox.db')
    if not os.path.exists(inbox):
        print(f'未找到收件箱：{inbox}')
        return 1

    db = appmod.db_manager
    conn = sqlite3.connect(inbox)
    conn.row_factory = sqlite3.Row
    rows = conn.execute(
        'SELECT idempotency_key, device_id, event_type, payload, created_at FROM sync_inbox '
        "WHERE event_type IN ('access', 'attendance') ORDER BY created_at"
    ).fetchall()
    conn.close()

    added = skipped = failed = 0
    for r in rows:
        try:
            payload = json.loads(r['payload']) if isinstance(r['payload'], str) else (r['payload'] or {})
        except (TypeError, ValueError):
            payload = {}
        device_id = (r['device_id'] or payload.get('device_id') or '').strip()
        name = str(payload.get('subject') or '未注册人员')
        ts = payload.get('ts') or r['created_at']
        try:
            stamp = __import__('datetime').datetime.fromtimestamp(float(ts)).strftime('%Y-%m-%d %H:%M:%S')
        except (TypeError, ValueError):
            stamp = None

        if stamp and _exists(db.sqlite_path, r['event_type'], device_id, name, stamp):
            skipped += 1
            continue
        if args.dry_run:
            added += 1
            continue
        ok = db.add_sync_record(device_id, r['event_type'], dict(payload, ts=ts))
        added += 1 if ok else 0
        failed += 0 if ok else 1

    print(f'收件箱事件 {len(rows)} 条：新增 {added}，已存在跳过 {skipped}，失败 {failed}'
          + ('（dry-run 未写入）' if args.dry_run else ''))
    return 0


def _exists(path, event_type, device_id, name, stamp):
    table = 'attendance_records' if str(event_type) == 'attendance' else 'access_records'
    conn = sqlite3.connect(path)
    try:
        cur = conn.execute(
            f'SELECT 1 FROM {table} WHERE device_id=? AND user_name=? AND timestamp=? LIMIT 1',
            (device_id, name, stamp),
        )
        return cur.fetchone() is not None
    finally:
        conn.close()


if __name__ == '__main__':
    sys.exit(main())
