"""
server.py - SPSS Statistics 安全実行 MCPサーバー

提供ツール(意図的に3つだけに絞る):
1. validate_spss_syntax : 実行せず安全検査のみ(エージェントの事前自己修正用)
2. execute_spss_syntax  : 検査 → バッチ実行 → 結果回収
3. get_spss_mcp_info    : サンドボックス設定の確認(秘密情報は含まない)

設計上、ここに分析支援機能は持たせない。
- シンタックスの正確な仕様 → IBM Documentation検索MCPで解決
- 分析手法の選択・解釈 → エージェントのSkillsで解決
このMCPは「安全な実行ゲートウェイ」に徹する。

起動方針(fail-soft 起動 + fail-closed 実行):
- 設定に問題があってもサーバーは必ず起動してツールを登録する。
  起動時クラッシュはクライアントからは「ツール未登録」にしか見えず
  原因究明が困難なため(IBM Bob の "Tool does not exist" 問題)。
- 設定が無効な間、実行系ツールは config_error を返して一切実行しない。
- 設定を直したら、クライアント再起動なしで次のツール呼び出しから復帰する。
"""

from __future__ import annotations

import sys
import threading
import uuid
from pathlib import Path

from mcp.server.fastmcp import FastMCP

from . import safety
from .audit import AuditLogger
from .config import Config, config_search_paths, load_config, workspace_diagnostics
from .executor import execute
from .safety import PathSandbox, validate_syntax

# --- 起動時初期化(fail-soft 起動 + fail-closed 実行) ---
# stdio の MCP サーバーが起動時例外で死ぬと、クライアント側では
# 「ツールが登録されない」ようにしか見えず、原因が全く分からない
# (IBM Bob では "Tool does not exist" になる)。そのため設定に問題が
# あってもプロセスは必ず起動してツールを登録し、呼び出しに対して
# 原因と直し方を応答する。実行系ツールは設定が有効になるまで一切
# 動かないので、安全方針(fail-closed)は変わらない。

CFG: Config | None = None
SANDBOX: PathSandbox | None = None
AUDIT = AuditLogger(None)
CONFIG_ERROR: str | None = None
_INIT_LOCK = threading.Lock()


def _init_runtime() -> None:
    """設定を読み込む。失敗してもサーバーは起動し続ける。"""
    global CFG, SANDBOX, AUDIT, CONFIG_ERROR
    try:
        cfg = load_config()
        sandbox = PathSandbox(cfg.allowed_directories)
        audit = AuditLogger(cfg.audit_log)
    except Exception as e:  # JSON構文エラー・サンドボックス違反・設定不備など
        CFG, SANDBOX, AUDIT = None, None, AuditLogger(None)
        CONFIG_ERROR = str(e) or type(e).__name__
        print(f"[spss-stats-mcp] 設定エラー: {CONFIG_ERROR}"
              "(サーバーは起動を継続します。get_spss_mcp_info で状態を確認"
              "できます)", file=sys.stderr)
        return
    CFG, SANDBOX, AUDIT, CONFIG_ERROR = cfg, sandbox, audit, None
    ws = f", workspace={cfg.workspace}" if cfg.workspace else ""
    print(f"[spss-stats-mcp] ready(config={cfg.config_path or '既定値'}, "
          f"executable={cfg.executable or '未検出'}{ws})", file=sys.stderr)


_init_runtime()

mcp = FastMCP("spss-stats-mcp")


def _config_error_payload() -> dict:
    return {
        "status": "config_error",
        "reason": CONFIG_ERROR,
        "config_search_paths": [str(p) for p in config_search_paths()],
        "fix": (
            "設定を修正してから、もう一度このツールを呼んでください"
            "(サーバーの再起動は不要です)。config.json の探索順: "
            "①環境変数 SPSS_STATS_MCP_CONFIG ②サーバーの cwd "
            "③リポジトリ直下 ④~/.spss-stats-mcp/config.json。"
            "config.json が無い場合は既定値(stats.exe 自動検出 + "
            "allowed_directories=[\"${workspace}\"])で動きます。"
            "${workspace} の解決先がおかしい場合は、MCP クライアント設定の "
            "env に SPSS_MCP_WORKSPACE=<プロジェクトルートの絶対パス> を"
            "追加してください。"),
    }


def _ensure_runtime() -> dict | None:
    """設定が無効なら再読込を試み、なお無効なら config_error 応答を返す。

    設定ファイルや環境変数を直した後、クライアント(Bob 等)を再起動
    しなくても次のツール呼び出しで自動復帰できるようにする。
    stats.exe 未検出のまま起動した場合も、呼び出しのたびに再検出を試みる
    (後から SPSS をインストール/パス修正したケースの自己回復)。
    """
    if CFG is None or not CFG.executable:
        with _INIT_LOCK:
            if CFG is None or not CFG.executable:
                _init_runtime()
    if CFG is None:
        return _config_error_payload()
    return None


def _effective_blocklists():
    """config による追加/解除を反映した実効ブロックリストを返す"""
    cmds = dict(safety.DEFAULT_BLOCKED_COMMANDS)
    cmds.update(CFG.safety.blocked_commands_extra)
    for name in CFG.safety.unblocked_commands:
        cmds.pop(name, None)
    return cmds, dict(safety.DEFAULT_BLOCKED_TOKENS)


def _load_syntax(syntax: str | None, syntax_file: str | None) -> tuple[str, str | None]:
    """インライン or ファイルからシンタックスを取得。(本文, エラー) を返す"""
    if bool(syntax) == bool(syntax_file):
        return "", "syntax と syntax_file はどちらか一方のみ指定してください。"
    if syntax:
        return syntax, None
    p = Path(syntax_file)
    if not p.is_absolute():
        return "", "syntax_file は絶対パスで指定してください。"
    if not SANDBOX.is_allowed(p):
        return "", (f"syntax_file が許可ディレクトリ外です: {p}"
                    f"(許可: {SANDBOX.describe()})")
    if not p.is_file():
        return "", f"syntax_file が見つかりません: {p}"
    try:
        # BOM付きUTF-8を透過的に処理
        return p.read_text(encoding="utf-8-sig", errors="replace"), None
    except OSError as e:
        return "", f"syntax_file 読み取りエラー: {e}"


@mcp.tool()
def validate_spss_syntax(syntax: str = "", syntax_file: str = "") -> dict:
    """SPSSシンタックスを【実行せずに】安全検査します。

    execute_spss_syntax の前に呼ぶことで、ブロックされる箇所を
    事前に把握し、シンタックスを修正できます。

    Args:
        syntax: 検査するSPSSシンタックス本文(インライン)
        syntax_file: 検査する .sps ファイルの絶対パス(syntaxと排他)

    Returns:
        ok: 実行可能なら true
        findings: 問題点のリスト(severity / rule / detail / line)
    """
    cfg_err = _ensure_runtime()
    if cfg_err:
        return {"ok": False, "findings": [
            {"severity": "block", "rule": "config",
             "detail": cfg_err["reason"], "line": None}], **cfg_err}
    text, err = _load_syntax(syntax or None, syntax_file or None)
    if err:
        return {"ok": False, "findings": [
            {"severity": "block", "rule": "input", "detail": err, "line": None}]}
    cmds, toks = _effective_blocklists()
    result = validate_syntax(
        text, SANDBOX,
        blocked_commands=cmds, blocked_tokens=toks,
        allow_begin_program=CFG.safety.allow_begin_program,
        max_syntax_bytes=CFG.safety.max_syntax_bytes)
    return result.to_dict()


@mcp.tool()
def execute_spss_syntax(
    syntax: str = "",
    syntax_file: str = "",
    working_directory: str = "",
    output_type: str = "",
    timeout_seconds: int = 0,
) -> dict:
    """SPSS Statisticsのシンタックスを安全検査のうえバッチ実行します。

    安全検査に1つでも引っかかると実行されません。その場合は
    findings を確認してシンタックスを修正してください。
    データの読み書きは設定された許可ディレクトリ内に限定されます。

    Args:
        syntax: 実行するSPSSシンタックス本文(インライン)
        syntax_file: 実行する .sps ファイルの絶対パス(syntaxと排他)
        working_directory: 作業ディレクトリ(省略時: syntax_fileの場所、
            または許可ディレクトリの先頭)。許可ディレクトリ内必須。
        output_type: 出力形式(既定: text)
        timeout_seconds: タイムアウト秒(既定/上限はサーバー設定に従う)

    Returns:
        status, return_code, output_content(実行結果本文),
        output_file, stdout, stderr, duration_seconds など
    """
    cfg_err = _ensure_runtime()
    if cfg_err:
        return cfg_err
    if not CFG.executable:
        # stats.exe 未検出。検出できなかった経緯は startup_diagnostics にある
        detail = next(
            (d["detail"] for d in CFG.startup_diagnostics
             if d.get("rule") == "executable_not_found"
             and d.get("severity") == "block"),
            "stats.exe が見つかりません。")
        return {"status": "config_error", "reason": detail,
                "diagnostics": CFG.startup_diagnostics}

    # --- 入力の取得 ---
    text, err = _load_syntax(syntax or None, syntax_file or None)
    if err:
        return {"status": "rejected", "reason": err}

    # --- 作業ディレクトリの決定とサンドボックス検査 ---
    if working_directory:
        wd = Path(working_directory)
    elif syntax_file:
        wd = Path(syntax_file).parent
    else:
        wd = Path(CFG.allowed_directories[0])
    if not wd.is_absolute() or not SANDBOX.is_allowed(wd):
        return {"status": "rejected",
                "reason": f"working_directory が許可ディレクトリ外です: {wd}"
                          f"(許可: {SANDBOX.describe()})"}
    if not wd.is_dir():
        return {"status": "rejected",
                "reason": f"working_directory が存在しません: {wd}"}

    # --- 出力形式・タイムアウトのクランプ(エージェント指定値を盲信しない) ---
    out_type = output_type or CFG.default_output_type
    if out_type not in CFG.allowed_output_types:
        return {"status": "rejected",
                "reason": f"output_type '{out_type}' は許可されていません"
                          f"(許可: {CFG.allowed_output_types})"}
    timeout = timeout_seconds or CFG.timeout_seconds
    timeout = max(1, min(timeout, CFG.max_timeout_seconds))

    # --- 静的安全検査(必須・スキップ不可) ---
    cmds, toks = _effective_blocklists()
    v = validate_syntax(
        text, SANDBOX,
        blocked_commands=cmds, blocked_tokens=toks,
        allow_begin_program=CFG.safety.allow_begin_program,
        max_syntax_bytes=CFG.safety.max_syntax_bytes)
    if not v.ok:
        AUDIT.record("rejected", reason="validation",
                     findings=[f.detail for f in v.findings
                               if f.severity == "block"],
                     preview=text[:120])
        return {"status": "rejected", "reason": "安全検査で拒否されました",
                **v.to_dict()}

    # --- 実行 ---
    result = execute(CFG, SANDBOX, text, str(wd), out_type, timeout)
    AUDIT.record(
        "executed", status=result.status, return_code=result.return_code,
        duration=result.duration_seconds, working_directory=str(wd),
        syntax_sha256=result.syntax_sha256, preview=text[:120],
        warnings=[f.detail for f in v.findings])
    d = result.to_dict()
    d["validation_warnings"] = [f.detail for f in v.findings]  # warnも返す
    return d


def _dir_status(root: Path) -> dict:
    """許可ディレクトリ1件の存在・書き込み可否を返す。

    書き込み可否は os.access() が Windows で信頼できないため、
    実際に小さな一時ファイルを作って確かめる(すぐ削除する)。
    """
    status = {"path": str(root), "exists": root.is_dir(), "writable": False}
    if status["exists"]:
        probe = root / f"_mcp_probe_{uuid.uuid4().hex[:8]}.tmp"
        try:
            probe.touch()
            probe.unlink()
            status["writable"] = True
        except OSError:
            pass
    return status


@mcp.tool()
def get_spss_mcp_info() -> dict:
    """このMCPサーバーの状態とサンドボックス設定を返します(秘密情報は含みません)。

    実行前に許可ディレクトリ・禁止コマンドを確認する用途に使ってください。
    status が "ok" 以外の場合は reason / diagnostics / fix に原因と直し方が
    入っています(設定を直したら再起動不要で、もう一度呼べば反映されます)。
    allowed_directories_detail で各ディレクトリの存在・書き込み可否が分かります。
    """
    cfg_err = _ensure_runtime()
    if cfg_err:
        return cfg_err
    cmds, toks = _effective_blocklists()
    return {
        "status": "ok" if CFG.executable else "executable_not_found",
        "backend": "stats_production",  # Desktop 版 stats.exe Production モード専用
        "executable": CFG.executable or None,
        "executable_source": CFG.executable_source,
        "command_template": CFG.command_template,
        "allowed_directories": SANDBOX.describe(),
        "allowed_directories_detail": [_dir_status(r) for r in SANDBOX.roots],
        # config で ${workspace} を使った場合の解決結果(未使用なら null)
        "workspace": CFG.workspace,
        "workspace_source": CFG.workspace_source,
        "diagnostics": CFG.startup_diagnostics + workspace_diagnostics(CFG),
        "allowed_output_types": CFG.allowed_output_types,
        "default_timeout_seconds": CFG.timeout_seconds,
        "max_timeout_seconds": CFG.max_timeout_seconds,
        "blocked_commands": cmds,
        "blocked_tokens": list(toks),
        "allow_begin_program": CFG.safety.allow_begin_program,
        # 設定の由来: config_path=null なら既定値("defaults")で動作中
        "config_source": CFG.config_source,
        "config_path": CFG.config_path,
        "config_search_paths": [str(p) for p in config_search_paths()],
    }


def main() -> None:
    mcp.run()


if __name__ == "__main__":
    main()
