"""
config.py - 設定ファイルの読み込みと検証

設定ファイルの探索順:
1. 環境変数 SPSS_STATS_MCP_CONFIG で指定されたパス
2. カレントディレクトリの config.json
3. このパッケージのリポジトリ直下の config.json
   (editable install / クローン直接実行の場合。MCPクライアントが
   どんな cwd でサーバーを起動しても見つかるようにするため)
4. ~/.spss-stats-mcp/config.json

config.json が無くても起動できる(既定値):
- executable          → 標準インストール場所から stats.exe を自動検出
- allowed_directories → ["${workspace}"]
- audit_log           → ~/.spss-stats-mcp/logs/audit.jsonl

パスの書き方:
- executable / allowed_directories / audit_log / SPSS_STATS_MCP_CONFIG は
  先頭の `~`(ホームディレクトリ)を展開する。config.json.example を
  マシン固有の絶対パスなしで共有できるようにするため。
- audit_log の相対パスは config.json のあるフォルダ基準で解決する
  (cwd 基準にすると MCP クライアントの起動方法次第で場所が変わるため)。

セキュリティ上の方針:
- パスワード等の秘密情報は設定値に直接書かず "{env:VAR名}" 形式で
  環境変数参照として書く(監査ログ・get_server_info に秘匿値を出さないため)
- ツールのパラメータとして認証情報を受け取らない(LLMの会話ログに残さない)
"""

from __future__ import annotations

import json
import os
import re
from dataclasses import dataclass, field
from pathlib import Path

_ENV_REF = re.compile(r"^\{env:([A-Za-z_][A-Za-z0-9_]*)\}$")

# allowed_directories / audit_log で使える特殊トークン。起動時に
# 「エージェントが管理しているワークスペース」に解決される。
# 解決順: ①環境変数 SPSS_MCP_WORKSPACE ②サーバープロセスのカレントディレクトリ
# (MCPクライアントの設定でサーバーの cwd をワークスペースにして起動する運用)
WORKSPACE_TOKEN = "${workspace}"

# 実行バックエンドは Desktop 版 IBM SPSS Statistics の stats.exe
# Production モード専用。stats.exe は .sps を直接バッチ実行できないため、
# MCP が一時 .spj(Production Job)を生成し -production silent で実行する
# (IBM Docs: "Running production jobs from a command line")。
#
# 既定 command_template。置換は executor 側で「引数リストの要素単位」に
# .format() される。
# プレースホルダー: {executable} {syntax_file} {output_file} {output_type} {job_file}
DEFAULT_COMMAND_TEMPLATE: list[str] = [
    "{executable}",
    "{job_file}",
    "-production", "silent",
]


@dataclass
class SafetyConfig:
    allow_begin_program: bool = False
    blocked_commands_extra: dict[str, str] = field(default_factory=dict)
    unblocked_commands: list[str] = field(default_factory=list)
    max_syntax_bytes: int = 1_000_000


@dataclass
class Config:
    # stats.exe のフルパス。見つからなかった場合は ""(サーバーは起動し、
    # validate は使える。execute は config_error を返す: fail-closed)
    executable: str
    allowed_directories: list[str]
    command_template: list[str] = field(
        default_factory=lambda: list(DEFAULT_COMMAND_TEMPLATE))
    # インライン .spj XML テンプレート(プレースホルダー
    # {syntax_file} {viewer_file} {output_file} {output_dir} {output_format})。
    # None なら executor の組み込み既定テンプレートを使う。
    spj_template: str | None = None
    default_output_type: str = "text"
    allowed_output_types: list[str] = field(
        default_factory=lambda: ["text", "html"])
    timeout_seconds: int = 300
    max_timeout_seconds: int = 1800
    max_output_chars: int = 50_000
    audit_log: str | None = "audit.jsonl"
    env: dict[str, str] = field(default_factory=dict)
    safety: SafetyConfig = field(default_factory=SafetyConfig)
    config_path: str | None = None
    # ${workspace} トークンが使われた場合の解決結果(未使用なら None)
    workspace: str | None = None
    workspace_source: str | None = None  # "env:SPSS_MCP_WORKSPACE" | "cwd"
    # 設定の由来: "file"(config.json)| "defaults"(ファイルなし・既定値)
    config_source: str = "file"
    # executable の由来: "env:SPSS_STATS_MCP_EXECUTABLE" | "config" |
    # "auto-detected" | None(未検出)
    executable_source: str | None = None
    # 起動時に気付いた問題(severity/rule/detail)。起動は止めず、
    # get_spss_mcp_info の diagnostics で確認できるようにする
    startup_diagnostics: list[dict] = field(default_factory=list)


def workspace_diagnostics(cfg: Config) -> list[dict[str, str]]:
    """ワークスペース解決に関する運用上の注意を返す。

    Bob は MCP サーバーの cwd をアプリ本体ディレクトリにして起動する場合が
    ある。その状態で ${workspace} を cwd から解決すると、実データのある
    プロジェクトではなく Bob 本体配下がサンドボックスになってしまう。
    """
    diagnostics: list[dict[str, str]] = []
    if cfg.workspace_source != "cwd" or not cfg.workspace:
        return diagnostics

    try:
        workspace = Path(cfg.workspace).resolve()
        bob_root = (Path.home() / "AppData" / "Local" / "Programs" /
                    "IBM Bob").resolve()
    except OSError:
        return diagnostics

    if workspace == bob_root or bob_root in workspace.parents:
        diagnostics.append({
            "severity": "warn",
            "rule": "bob_workspace_resolved_from_cwd",
            "detail": (
                "${workspace} が IBM Bob 本体ディレクトリに解決されています。"
                "Bob では cwd が期待どおり渡らない場合があるため、MCP 設定の "
                "env に SPSS_MCP_WORKSPACE=<実データのあるプロジェクトルート> "
                "を明示してください。"
            ),
        })
    return diagnostics


def _expand_user_path(value: str | Path) -> Path:
    """先頭の `~` をホームディレクトリに展開した Path を返す。

    config.json を各マシンのユーザー名入り絶対パスなしで書けるようにする
    (例: "~/.spss-stats-mcp/logs/audit.jsonl")。展開しないと `~` という名の
    相対ディレクトリとして解釈されてしまうため、パス系設定値は必ずここを通す。
    """
    return Path(value).expanduser()


def _resolve_env_refs(value: str) -> str:
    """"{env:NAME}" 形式の値を環境変数で解決する"""
    m = _ENV_REF.match(value)
    if m:
        name = m.group(1)
        v = os.environ.get(name)
        if v is None:
            raise ValueError(f"環境変数 {name} が未設定です(config内で参照されています)")
        return v
    return value


def resolve_workspace() -> tuple[Path, str]:
    """${workspace} トークンの解決先を返す。(パス, 由来) のタプル。

    1. 環境変数 SPSS_MCP_WORKSPACE(MCPクライアント設定で明示指定する場合)
    2. サーバープロセスのカレントディレクトリ
       (クライアント設定の cwd をワークスペースにして起動する運用が前提)
    """
    env_ws = os.environ.get("SPSS_MCP_WORKSPACE")
    if env_ws:
        return Path(env_ws), "env:SPSS_MCP_WORKSPACE"
    return Path.cwd(), "cwd"


def ensure_safe_sandbox_root(directory: str | Path) -> None:
    """allowed_directories の1エントリが「広すぎる」場合に ValueError を出す。

    ${workspace} が想定外の場所(ホームディレクトリや C:\\ 直下など)に
    解決された場合や、設定ミスでシステム領域が指定された場合に、
    サンドボックスが事実上無意味になるのを起動時に防ぐ(fail-fast)。
    """
    rp = Path(directory).resolve()

    # ドライブ/ファイルシステムのルート(C:\ や / や \\server\share)
    if rp.parent == rp:
        raise ValueError(
            f"allowed_directories にルートディレクトリは指定できません: {rp}。"
            "サンドボックスが無意味になります。プロジェクト用フォルダを指定してください。")

    # ホームディレクトリそのもの、またはその親(C:\Users 等)
    home = Path.home().resolve()
    if rp == home or rp in home.parents:
        raise ValueError(
            f"allowed_directories にホームディレクトリ({home})やその親は"
            f"指定できません: {rp}。範囲が広すぎます。"
            "プロジェクト用フォルダを指定してください。")

    # Windows のシステム領域(その配下も含めて拒否)
    for var in ("SystemRoot", "ProgramFiles", "ProgramFiles(x86)", "ProgramData"):
        d = os.environ.get(var)
        if not d:
            continue
        try:
            dp = Path(d).resolve()
        except OSError:
            continue
        if rp == dp or dp in rp.parents:
            raise ValueError(
                f"allowed_directories にシステムディレクトリ({dp})配下は"
                f"指定できません: {rp}")


def _repo_root() -> Path | None:
    """このパッケージがリポジトリ/ソースツリーから動いている場合、その root を返す。

    editable install(pip install -e)やクローン直接実行では
    <repo>/src/spss_stats_mcp/config.py という配置なので、上位階層に
    pyproject.toml(または config.json.example)が見つかる。
    通常の site-packages インストールでは見つからず None を返す。
    cwd がどこであっても config.json に到達できるようにするための探索。
    """
    here = Path(__file__).resolve()
    for parent in list(here.parents)[:4]:
        try:
            if (parent / "pyproject.toml").is_file() or \
                    (parent / "config.json.example").is_file():
                return parent
        except OSError:
            continue
    return None


def config_search_paths() -> list[Path]:
    """config.json の探索候補を優先順で返す(診断メッセージにも使う)。"""
    candidates: list[Path] = []
    env_path = os.environ.get("SPSS_STATS_MCP_CONFIG")
    if env_path:
        candidates.append(_expand_user_path(env_path))
    candidates.append(Path.cwd() / "config.json")
    repo = _repo_root()
    if repo is not None:
        candidates.append(repo / "config.json")
    candidates.append(Path.home() / ".spss-stats-mcp" / "config.json")
    return candidates


def find_config_path() -> Path | None:
    for c in config_search_paths():
        try:
            if c.is_file():
                return c
        except OSError:
            continue
    return None


def _version_sort_key(path: Path) -> tuple[int, str]:
    """バージョン番号付きディレクトリ(…\\Statistics\\29\\stats.exe)の降順ソート用"""
    m = re.search(r"(\d+)", path.parent.name)
    return (int(m.group(1)) if m else 0, str(path))


def find_spss_executable() -> Path | None:
    """Desktop 版 IBM SPSS Statistics の stats.exe を標準的な場所から自動検出する。

    config.json が無い/executable 未指定でも動くようにするための探索。
    複数バージョンが見つかった場合は新しいバージョンを優先する。
    """
    candidates: list[Path] = []
    for var in ("ProgramFiles", "ProgramFiles(x86)"):
        base = os.environ.get(var)
        if not base:
            continue
        pf = Path(base)
        # v29 以降の既定レイアウト(バージョン番号なし)
        candidates.append(pf / "IBM" / "SPSS Statistics" / "stats.exe")
        # バージョン番号付きレイアウト(v28 以前、およびカスタム構成)
        for pattern in ("IBM/SPSS Statistics/*/stats.exe",
                        "IBM/SPSS/Statistics/*/stats.exe"):
            try:
                candidates.extend(sorted(
                    pf.glob(pattern), key=_version_sort_key, reverse=True))
            except OSError:
                continue
    for c in candidates:
        try:
            if c.is_file():
                return c
        except OSError:
            continue
    return None


def _resolve_executable(
    raw_value: str | None, diagnostics: list[dict],
) -> tuple[str, str | None]:
    """stats.exe のパスを決める。(パス, 由来) を返す。見つからなければ ("", None)。

    優先順: ①環境変数 SPSS_STATS_MCP_EXECUTABLE ②config の executable
    ③標準インストール場所からの自動検出。
    上位の指定が「あるのに存在しない」場合は警告を診断に積んで次の候補へ進む。
    どこにも無くても起動は止めない(execute 時に fail-closed で拒否され、
    get_spss_mcp_info で原因を確認できる)。
    """
    sources: list[tuple[str, str]] = []
    env_exe = os.environ.get("SPSS_STATS_MCP_EXECUTABLE")
    if env_exe:
        sources.append((env_exe, "env:SPSS_STATS_MCP_EXECUTABLE"))
    if raw_value:
        sources.append((str(raw_value), "config"))
    for value, source in sources:
        try:
            p = _expand_user_path(_resolve_env_refs(value))
        except ValueError as e:  # "{env:VAR}" が未設定
            diagnostics.append({
                "severity": "warn", "rule": "executable_not_found",
                "detail": f"{source} の executable を解決できません: {e}"})
            continue
        if p.is_file():
            return str(p), source
        diagnostics.append({
            "severity": "warn", "rule": "executable_not_found",
            "detail": f"{source} の stats.exe が存在しません: {p}。"
                      "他の候補にフォールバックします。"})
    auto = find_spss_executable()
    if auto is not None:
        return str(auto), "auto-detected"
    diagnostics.append({
        "severity": "block", "rule": "executable_not_found",
        "detail": (
            "stats.exe が見つかりません。IBM SPSS Statistics(Desktop 版)を"
            "インストールするか、config.json の 'executable' または環境変数 "
            "SPSS_STATS_MCP_EXECUTABLE にフルパスを設定してください。"
            "validate_spss_syntax(安全検査)は stats.exe なしでも使えます。")})
    return "", None


def load_config() -> Config:
    """設定を読み込む。config.json が無い場合は既定値で構成する。

    安全性に関わる誤設定(JSON構文エラー・広すぎる allowed_directories・
    廃止済み backend)は例外を投げる。server 側はこれを捕捉してサーバー自体は
    起動継続し、ツール応答でエラー内容を返す(fail-soft 起動 + fail-closed 実行)。
    """
    diagnostics: list[dict] = []
    path = find_config_path()
    if path is None:
        # config.json なし: 既定値で起動(どの環境でもゼロ設定で動くように)
        raw: dict = {}
        config_source = "defaults"
        searched = ", ".join(str(p) for p in config_search_paths())
        diagnostics.append({
            "severity": "info", "rule": "config_defaults",
            "detail": ("config.json が見つからないため既定値で起動しました"
                       "(stats.exe 自動検出、allowed_directories="
                       f"[\"{WORKSPACE_TOKEN}\"])。探索場所: {searched}")})
    else:
        with open(path, encoding="utf-8") as f:
            try:
                raw = json.load(f)
            except json.JSONDecodeError as e:
                raise ValueError(
                    f"config.json の JSON 構文エラー({path}): {e}") from e
        config_source = "file"

    # 旧設定の "backend" キー: stats_production(現在の唯一のモード)は
    # 黙って受け入れ、廃止済みの statisticsb 等は明示エラーにする(fail-fast)。
    backend = raw.get("backend")
    if backend is not None and backend != "stats_production":
        raise ValueError(
            f"config.json の 'backend': '{backend}' はサポートされていません。"
            "本MCPは Desktop 版 stats.exe の Production モード専用です"
            "(statisticsb / Statistics Server サポートは削除されました)。"
            "'backend' キーを削除し、'executable' に stats.exe のパスを"
            "指定してください。")

    exe, exe_source = _resolve_executable(raw.get("executable"), diagnostics)

    safety_raw = raw.get("safety", {})
    safety = SafetyConfig(
        allow_begin_program=bool(safety_raw.get("allow_begin_program", False)),
        blocked_commands_extra=dict(safety_raw.get("blocked_commands_extra", {})),
        unblocked_commands=[s.upper() for s in safety_raw.get("unblocked_commands", [])],
        max_syntax_bytes=int(safety_raw.get("max_syntax_bytes", 1_000_000)),
    )

    # command_template が明示されていればそれを尊重(後方互換)。
    # 無ければ stats.exe Production モードの既定テンプレートを使う。
    template = raw.get("command_template") or DEFAULT_COMMAND_TEMPLATE
    spj_template = raw.get("spj_template")
    env = {k: _resolve_env_refs(str(v)) for k, v in raw.get("env", {}).items()}

    # ${workspace} トークンの解決(allowed_directories / audit_log で使用可)
    # audit_log 既定はホーム配下(ワークスペース外なのでエージェント自身が
    # ログを改変できず、cwd がどこでも同じ場所に記録される)
    default_audit = str(Path.home() / ".spss-stats-mcp" / "logs" / "audit.jsonl")
    audit_log_raw = raw.get("audit_log", default_audit)
    # allowed_directories 未指定はワークスペース1つ(ゼロ設定運用の既定)
    allowed_raw = [str(d) for d in
                   (raw.get("allowed_directories") or [WORKSPACE_TOKEN])]
    uses_workspace = any(WORKSPACE_TOKEN in d for d in allowed_raw) or (
        audit_log_raw is not None and WORKSPACE_TOKEN in str(audit_log_raw))
    workspace: str | None = None
    workspace_source: str | None = None
    if uses_workspace:
        ws_path, workspace_source = resolve_workspace()
        workspace = str(ws_path.resolve())
        allowed_raw = [d.replace(WORKSPACE_TOKEN, workspace) for d in allowed_raw]
        if audit_log_raw is not None:
            audit_log_raw = str(audit_log_raw).replace(WORKSPACE_TOKEN, workspace)

    # `~` をホームディレクトリに展開(${workspace} 置換の後に行う)
    allowed_raw = [str(_expand_user_path(d)) for d in allowed_raw]
    if audit_log_raw is not None:
        audit_path = _expand_user_path(audit_log_raw)
        # 相対パスは config.json のあるフォルダ基準で解決する。
        # cwd 基準だと MCP クライアントがどこでサーバーを起動したか次第で
        # ログの場所が変わってしまう(今回の Bob 問題と同根)ため。
        if not audit_path.is_absolute():
            base = path.parent if path is not None \
                else Path.home() / ".spss-stats-mcp"
            audit_path = base / audit_path
        audit_log_raw = str(audit_path)

    # サンドボックスとして広すぎるディレクトリは起動時に拒否する(fail-fast)
    for d in allowed_raw:
        ensure_safe_sandbox_root(d)

    return Config(
        executable=exe,
        allowed_directories=allowed_raw,
        command_template=[str(t) for t in template],
        spj_template=str(spj_template) if spj_template is not None else None,
        default_output_type=str(raw.get("default_output_type", "text")),
        allowed_output_types=list(raw.get("allowed_output_types", ["text", "html"])),
        timeout_seconds=int(raw.get("timeout_seconds", 300)),
        max_timeout_seconds=int(raw.get("max_timeout_seconds", 1800)),
        max_output_chars=int(raw.get("max_output_chars", 50_000)),
        audit_log=audit_log_raw,
        env=env,
        safety=safety,
        config_path=str(path) if path is not None else None,
        workspace=workspace,
        workspace_source=workspace_source,
        config_source=config_source,
        executable_source=exe_source,
        startup_diagnostics=diagnostics,
    )
