"""
audit.py - 監査ログ(JSONL)

AIエージェントによる実行は人間の目を通らないことがあるため、
「いつ・何が・どう実行されたか」を必ず追跡可能にする。

記録方針:
- シンタックス本文そのものは記録しない(個人情報・機密データが
  含まれ得るため)。代わりに SHA-256 ハッシュと先頭120文字の
  プレビューを記録し、必要時に突合できるようにする。
- 認証情報・環境変数の値は一切記録しない。
"""

from __future__ import annotations

import datetime
import json
from pathlib import Path


class AuditLogger:
    def __init__(self, log_path: str | None):
        self.path = Path(log_path).expanduser() if log_path else None
        if self.path:
            self.path.parent.mkdir(parents=True, exist_ok=True)

    def record(self, event: str, **fields) -> None:
        if not self.path:
            return
        entry = {
            "ts": datetime.datetime.now(datetime.timezone.utc).isoformat(),
            "event": event,
            **fields,
        }
        try:
            with open(self.path, "a", encoding="utf-8") as f:
                f.write(json.dumps(entry, ensure_ascii=False) + "\n")
        except OSError:
            # 監査ログ失敗で本処理を止めない(ただし標準エラーには出す)
            import sys
            print(f"[audit] write failed: {self.path}", file=sys.stderr)
