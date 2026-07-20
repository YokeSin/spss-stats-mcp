"""ランチャー(bin/spss-stats-mcp.cmd)から呼ばれる起動補助スクリプト。

目的: MCP クライアントには「ランチャーの絶対パス1つ」を書くだけでよい、
という状態を作る(Python のパス調べ・pip install・cwd 設定を不要にする)。

- pip install されていなくても、リポジトリの src/ を直接 import して起動する
  (クローンした内容がそのまま動く。editable install とも共存する)。
- 依存(mcp SDK)が無い場合は、日本語の導入手順を stderr に出して終了する
  (stdio を汚さないので MCP クライアントのログでそのまま読める)。
"""

import sys
from pathlib import Path

REPO = Path(__file__).resolve().parents[1]
SRC = REPO / "src"

# リポジトリの src/ を最優先にする(クローンした内容がそのまま動く)
if SRC.is_dir():
    sys.path.insert(0, str(SRC))

try:
    import mcp  # noqa: F401
except ImportError:
    sys.stderr.write(
        "[spss-stats-mcp] Python パッケージ 'mcp' が見つかりません。\n"
        f"  使用中の Python: {sys.executable}\n"
        "  次のどちらかで導入してください:\n"
        f"    1) {REPO}\\setup.cmd を一度実行する(推奨。専用 .venv を作成)\n"
        "    2) この Python に  python -m pip install mcp  を実行する\n")
    sys.exit(1)

from spss_stats_mcp.server import main  # noqa: E402

main()
