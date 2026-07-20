"""
test_executor.py - stats.exe Production モード実行まわりのテスト

実行: python -m pytest tests/ -v
SPSS本体は不要(コマンド生成・.spj生成・パス構築の純粋ロジックのみ)。
"""
import json
import locale
import os
import sys
import tempfile
from pathlib import Path

sys.path.insert(0, str(Path(__file__).parent.parent / "src"))

from spss_stats_mcp import config as config_mod
from spss_stats_mcp.config import (
    Config, DEFAULT_COMMAND_TEMPLATE, WORKSPACE_TOKEN,
    config_search_paths, ensure_safe_sandbox_root, load_config,
    workspace_diagnostics)
from spss_stats_mcp.executor import (
    DEFAULT_SPJ_TEMPLATE, build_command, build_spj, _run_paths,
    wrap_syntax_for_oms, _spss_str, _decode_output, classify_stderr)
from spss_stats_mcp.safety import PathSandbox

# 空白入りの実行ファイルパス(Desktop版の実際のパスを模す)
STATS_EXE = "C:\\Program Files\\IBM\\SPSS Statistics\\stats.exe"


# --- コマンド生成: stats.exe <job>.spj -production silent ---
def test_command_generation():
    cmd = build_command(
        DEFAULT_COMMAND_TEMPLATE,
        STATS_EXE,
        syntax_file="C:\\work\\run.sps",
        output_file="C:\\work\\run.txt",
        output_type="text",
        job_file="C:\\work\\run.spj",
    )
    assert cmd == [STATS_EXE, "C:\\work\\run.spj", "-production", "silent"]


# --- 空白入りパスが shell=False で安全(=1つのargvのまま)であること ---
def test_exe_path_with_spaces_is_single_arg():
    cmd = build_command(
        DEFAULT_COMMAND_TEMPLATE,
        STATS_EXE,
        syntax_file="C:\\my work\\run.sps",
        output_file="C:\\my work\\run.txt",
        output_type="text",
        job_file="C:\\my work\\run.spj",
    )
    # 実行ファイルもジョブファイルも分割されず、それぞれ1要素であること
    assert cmd[0] == STATS_EXE
    assert " " in cmd[0]
    assert cmd[1] == "C:\\my work\\run.spj"
    # シェルに渡さないので、引数数はテンプレート通り固定
    assert len(cmd) == 4


# --- .spj 生成: 必要な要素とパスが含まれること ---
def test_build_spj_contains_paths_and_namespace():
    spj = build_spj(
        DEFAULT_SPJ_TEMPLATE,
        syntax_file="C:\\work\\run.sps",
        output_file="C:\\work\\run.txt",
        output_format="text",
        viewer_file="C:\\work\\run.spv",
    )
    assert "http://www.ibm.com/software/analytics/spss/xml/production" in spj
    assert 'syntaxPath="C:\\work\\run.sps"' in spj
    # .spj の <output> は使い捨ての Viewer(.spv)を指す。実出力は OMS が回収する。
    assert 'outputPath="C:\\work\\run.spv"' in spj
    # .spj では出力フォーマットを制御しない(outputFormat 属性は持たせない)
    assert "outputFormat" not in spj
    # プレースホルダーが残っていないこと
    assert "{syntax_file}" not in spj
    assert "{viewer_file}" not in spj


def test_build_spj_viewer_defaults_to_output_file():
    # viewer_file 省略時は後方互換で output_file を流用する
    spj = build_spj(
        DEFAULT_SPJ_TEMPLATE,
        syntax_file="C:\\w\\a.sps",
        output_file="C:\\w\\a.txt",
        output_format="text",
    )
    assert 'outputPath="C:\\w\\a.txt"' in spj


def test_build_spj_xml_escapes_special_chars():
    spj = build_spj(
        DEFAULT_SPJ_TEMPLATE,
        syntax_file="C:\\a&b\\run.sps",
        output_file="C:\\a&b\\run.txt",
        output_format="text",
    )
    assert "a&amp;b" in spj  # & がXMLエスケープされている


def test_build_spj_custom_template_override():
    tpl = '<job><syntax path="{syntax_file}"/><out>{output_file}</out></job>'
    spj = build_spj(tpl, "C:\\w\\a.sps", "C:\\w\\a.txt", "text")
    assert spj == '<job><syntax path="C:\\w\\a.sps"/><out>C:\\w\\a.txt</out></job>'


# --- OMS 注入: 出力を text/html として直接回収する仕掛け ---
def test_wrap_syntax_for_oms_text():
    user = "DESCRIPTIVES VARIABLES=x /STATISTICS=MEAN."
    wrapped = wrap_syntax_for_oms(
        user, "C:\\work\\run.txt", "text", "MCP_abc123")
    # OMS が先頭、OMSEND が末尾、ユーザーのシンタックスはそのまま挟まれる
    assert wrapped.startswith("OMS ")
    assert "FORMAT=TEXT" in wrapped
    assert "OUTFILE='C:\\work\\run.txt'" in wrapped
    assert user in wrapped
    assert "/TAG='MCP_abc123'." in wrapped
    assert "OMSEND TAG=['MCP_abc123']." in wrapped


def test_wrap_syntax_for_oms_html_format():
    wrapped = wrap_syntax_for_oms(
        "FREQUENCIES VARIABLES=x.", "C:\\w\\o.html", "html", "MCP_x")
    assert "FORMAT=HTML" in wrapped
    assert "FORMAT=TEXT" not in wrapped


def test_wrap_syntax_for_oms_excludes_logs_and_charts():
    # コマンド・ログ(注入した OMS 自身のエコー)や画像系は回収対象外にする
    wrapped = wrap_syntax_for_oms("DESCRIPTIVES VARIABLES=x.", "o.txt", "text", "T")
    assert "/SELECT TABLES TEXTS HEADINGS WARNINGS" in wrapped
    assert "LOGS" not in wrapped
    assert "CHARTS" not in wrapped


def test_wrap_syntax_for_oms_escapes_single_quote_in_path():
    # 許可ディレクトリ名に ' が含まれても OMS の OUTFILE='...' が壊れないこと
    wrapped = wrap_syntax_for_oms(
        "DESCRIPTIVES VARIABLES=x.", "C:\\o'brien\\run.txt", "text", "MCP_1")
    assert "OUTFILE='C:\\o''brien\\run.txt'" in wrapped


def test_spss_str_doubles_single_quotes():
    assert _spss_str("a'b") == "a''b"
    assert _spss_str("plain") == "plain"


# --- 出力デコード: Unicode/コードページ両モードのSPSS出力を読めること ---
def test_decode_output_utf8_with_bom():
    # Unicodeモードのテキスト出力(BOM付きUTF-8)。BOMは剥がれること。
    raw = "記述統計 Mean=49.5".encode("utf-8-sig")
    assert _decode_output(raw) == "記述統計 Mean=49.5"


def test_decode_output_utf8_no_bom():
    # BOM無しUTF-8(HTML等)やASCIIはそのまま読めること。
    assert _decode_output("Descriptives Mean=49.5".encode("utf-8")) \
        == "Descriptives Mean=49.5"


def test_decode_output_codepage_fallback():
    # コードページモードのSPSS出力を模す。cp932バイト列はUTF-8として破綻するため
    # ロケールのコードページにフォールバックする。例外を出さず必ずstrを返すこと。
    raw = "記述統計量".encode("cp932")
    try:
        raw.decode("utf-8")
        utf8_ok = True
    except UnicodeDecodeError:
        utf8_ok = False
    assert not utf8_ok  # フォールバックが働く前提条件
    decoded = _decode_output(raw)
    assert isinstance(decoded, str) and decoded != ""
    # ロケールのコードページが cp932 の環境では正しく復元される
    enc = locale.getpreferredencoding(False).lower().replace("-", "")
    if enc in ("cp932", "ms932", "shiftjis", "shiftjis2004", "932"):
        assert decoded == "記述統計量"


# --- stderr 分類: 成功時の非致命的なSPSS/Java警告を短く返す ---
def test_classify_success_stderr_java_warning():
    stderr = (
        "java.io.FileNotFoundException: "
        "C:\\Users\\me\\AppData\\Roaming\\IBM\\SPSS Statistics\\one\\extensions\\"
        "STATS_MAKE_CATALOG.xml\r\n"
        "\tat java.base/java.io.FileInputStream.open(Unknown Source)\r\n"
    )
    summary, warnings = classify_stderr(stderr, "success")
    assert "java.io.FileNotFoundException" in summary
    assert warnings
    assert "非致命的" in warnings[0]
    assert "output_content" in warnings[0]


def test_classify_error_stderr_has_summary_but_no_success_warning():
    summary, warnings = classify_stderr("Fatal SPSS error", "error")
    assert summary == "Fatal SPSS error"
    assert warnings == []


# --- allowed_directories 外に一時ファイル・出力が作られないこと ---
def test_run_paths_stay_inside_sandbox():
    sandbox_dir = Path(tempfile.mkdtemp())
    sb = PathSandbox([str(sandbox_dir)])
    syntax_file, output_file, job_file, viewer_file = _run_paths(
        sandbox_dir, "abc123", "text")
    # 一時 .sps / 出力 / .spj / .spv はすべてサンドボックス内
    for p in (syntax_file, output_file, job_file, viewer_file):
        assert sb.is_allowed(p), f"{p} がサンドボックス外"
        assert sandbox_dir in p.parents

    # サンドボックス外のパスは弾かれること(対比)
    outside = Path(tempfile.mkdtemp()) / "evil.spj"
    assert not sb.is_allowed(outside)


def test_run_paths_creates_job_and_viewer():
    wd = Path(tempfile.mkdtemp())
    _, _, job, viewer = _run_paths(wd, "id1", "text")
    # .spj(実行用)と使い捨て .spv(Viewer 逃がし先)を必ず作る
    assert job.suffix == ".spj"
    assert viewer.suffix == ".spv"


def test_run_paths_output_extension_by_type():
    wd = Path(tempfile.mkdtemp())
    _, out_text, _, _ = _run_paths(wd, "t", "text")
    _, out_html, _, _ = _run_paths(wd, "h", "html")
    assert out_text.suffix == ".txt"
    assert out_html.suffix == ".html"


# --- config: 読み込みと検証 ---
def _write_config(tmp: Path, **overrides) -> Path:
    """fake実行ファイルとconfig.jsonを作り、configパスを返す"""
    fake_exe = tmp / "fake_stats.exe"
    fake_exe.write_text("", encoding="utf-8")
    cfg = {
        "executable": str(fake_exe),
        "allowed_directories": [str(tmp)],
    }
    cfg.update(overrides)
    cfg_path = tmp / "config.json"
    cfg_path.write_text(json.dumps(cfg), encoding="utf-8")
    return cfg_path


def _load(cfg_path: Path):
    old = os.environ.get("SPSS_STATS_MCP_CONFIG")
    os.environ["SPSS_STATS_MCP_CONFIG"] = str(cfg_path)
    try:
        return load_config()
    finally:
        if old is None:
            os.environ.pop("SPSS_STATS_MCP_CONFIG", None)
        else:
            os.environ["SPSS_STATS_MCP_CONFIG"] = old


def test_config_default_template_is_production():
    tmp = Path(tempfile.mkdtemp())
    cfg = _load(_write_config(tmp))
    assert cfg.command_template == DEFAULT_COMMAND_TEMPLATE
    assert "-production" in cfg.command_template


def test_config_legacy_stats_production_backend_accepted():
    # 旧 config の "backend": "stats_production" は無害なので受け入れる
    tmp = Path(tempfile.mkdtemp())
    cfg = _load(_write_config(tmp, backend="stats_production"))
    assert cfg.command_template == DEFAULT_COMMAND_TEMPLATE


def test_config_statisticsb_backend_rejected():
    # 廃止した statisticsb バックエンドは fail-fast でエラーにする
    tmp = Path(tempfile.mkdtemp())
    try:
        _load(_write_config(tmp, backend="statisticsb"))
        assert False, "statisticsb はエラーになるべき"
    except ValueError:
        pass


def test_config_unknown_backend_rejected():
    tmp = Path(tempfile.mkdtemp())
    try:
        _load(_write_config(tmp, backend="bogus"))
        assert False, "未知backendはエラーになるべき"
    except ValueError:
        pass


def test_config_explicit_command_template_respected():
    tmp = Path(tempfile.mkdtemp())
    custom = ["{executable}", "{job_file}", "-production", "silent", "-extra"]
    cfg = _load(_write_config(tmp, command_template=custom))
    assert cfg.command_template == custom  # 既存ユーザーの明示指定は尊重


def test_config_spj_template_loaded():
    tmp = Path(tempfile.mkdtemp())
    cfg = _load(_write_config(
        tmp, spj_template="<job>{syntax_file}</job>"))
    assert cfg.spj_template == "<job>{syntax_file}</job>"


# --- config: ${workspace} トークンの解決 ---
def test_workspace_token_resolves_from_env_var():
    tmp = Path(tempfile.mkdtemp())
    ws = Path(tempfile.mkdtemp())
    cfg_path = _write_config(tmp, allowed_directories=[WORKSPACE_TOKEN])
    os.environ["SPSS_MCP_WORKSPACE"] = str(ws)
    try:
        cfg = _load(cfg_path)
    finally:
        os.environ.pop("SPSS_MCP_WORKSPACE", None)
    assert cfg.allowed_directories == [str(ws.resolve())]
    assert cfg.workspace == str(ws.resolve())
    assert cfg.workspace_source == "env:SPSS_MCP_WORKSPACE"
    # サンドボックスもワークスペースを指すこと
    sb = PathSandbox(cfg.allowed_directories)
    assert sb.is_allowed(ws / "data.csv")


def test_workspace_diagnostics_warns_for_bob_cwd_workspace():
    bob_root = Path.home() / "AppData" / "Local" / "Programs" / "IBM Bob"
    cfg = Config(
        executable=STATS_EXE,
        allowed_directories=[str(bob_root)],
        workspace=str(bob_root),
        workspace_source="cwd",
    )
    diagnostics = workspace_diagnostics(cfg)
    assert diagnostics
    assert diagnostics[0]["severity"] == "warn"
    assert "SPSS_MCP_WORKSPACE" in diagnostics[0]["detail"]


def test_workspace_diagnostics_no_warn_for_explicit_env_workspace():
    bob_root = Path.home() / "AppData" / "Local" / "Programs" / "IBM Bob"
    cfg = Config(
        executable=STATS_EXE,
        allowed_directories=[str(bob_root)],
        workspace=str(bob_root),
        workspace_source="env:SPSS_MCP_WORKSPACE",
    )
    assert workspace_diagnostics(cfg) == []


def test_workspace_token_resolves_from_cwd():
    tmp = Path(tempfile.mkdtemp())
    ws = Path(tempfile.mkdtemp())
    cfg_path = _write_config(tmp, allowed_directories=[WORKSPACE_TOKEN])
    old_cwd = os.getcwd()
    old_env = os.environ.pop("SPSS_MCP_WORKSPACE", None)
    os.chdir(ws)
    try:
        cfg = _load(cfg_path)
    finally:
        os.chdir(old_cwd)
        if old_env is not None:
            os.environ["SPSS_MCP_WORKSPACE"] = old_env
    assert cfg.workspace_source == "cwd"
    assert cfg.allowed_directories == [str(ws.resolve())]


def test_workspace_token_in_audit_log():
    tmp = Path(tempfile.mkdtemp())
    ws = Path(tempfile.mkdtemp())
    cfg_path = _write_config(
        tmp, audit_log=WORKSPACE_TOKEN + "/logs/audit.jsonl")
    os.environ["SPSS_MCP_WORKSPACE"] = str(ws)
    try:
        cfg = _load(cfg_path)
    finally:
        os.environ.pop("SPSS_MCP_WORKSPACE", None)
    # 区切り文字は Path 経由で正規化され得るため、パスとして等価か確認する
    assert Path(cfg.audit_log) == ws.resolve() / "logs" / "audit.jsonl"


def test_config_without_workspace_token_has_no_workspace():
    tmp = Path(tempfile.mkdtemp())
    cfg = _load(_write_config(tmp))
    assert cfg.workspace is None
    assert cfg.workspace_source is None


# --- config: cwd 非依存の探索と configレス起動(IBM Bob 問題の恒久対応) ---
def test_config_search_paths_include_repo_root(monkeypatch, tmp_path):
    # MCPクライアントが cwd をどこにして起動しても、パッケージ自身の位置から
    # リポジトリ直下の config.json に到達できること
    monkeypatch.chdir(tmp_path)  # cwd がリポジトリ外でも、の再現
    monkeypatch.delenv("SPSS_STATS_MCP_CONFIG", raising=False)
    paths = config_search_paths()
    repo_cfg = Path(config_mod.__file__).resolve().parents[2] / "config.json"
    assert repo_cfg in paths
    # 優先順: cwd → リポジトリ直下 → ホーム
    assert paths.index(tmp_path / "config.json") < paths.index(repo_cfg)
    assert paths.index(repo_cfg) < paths.index(
        Path.home() / ".spss-stats-mcp" / "config.json")


def test_load_config_without_file_uses_defaults(monkeypatch, tmp_path):
    # config.json が一切見つからなくても既定値で Config が構成されること
    fake_exe = tmp_path / "stats.exe"
    fake_exe.write_text("", encoding="utf-8")
    ws = tmp_path / "proj"
    ws.mkdir()
    monkeypatch.setattr(config_mod, "find_config_path", lambda: None)
    monkeypatch.setenv("SPSS_STATS_MCP_EXECUTABLE", str(fake_exe))
    monkeypatch.setenv("SPSS_MCP_WORKSPACE", str(ws))
    monkeypatch.delenv("SPSS_STATS_MCP_CONFIG", raising=False)
    cfg = config_mod.load_config()
    assert cfg.config_source == "defaults"
    assert cfg.config_path is None
    assert cfg.executable == str(fake_exe)
    assert cfg.executable_source == "env:SPSS_STATS_MCP_EXECUTABLE"
    assert cfg.allowed_directories == [str(ws.resolve())]
    assert Path(cfg.audit_log) == \
        Path.home() / ".spss-stats-mcp" / "logs" / "audit.jsonl"
    assert any(d["rule"] == "config_defaults" for d in cfg.startup_diagnostics)


def test_config_executable_env_var_beats_config(monkeypatch, tmp_path):
    # SPSS_STATS_MCP_EXECUTABLE は config.json の executable より優先される
    env_exe = tmp_path / "env_stats.exe"
    env_exe.write_text("", encoding="utf-8")
    cfg_path = _write_config(tmp_path)  # config 側にも実在する fake exe がある
    monkeypatch.setenv("SPSS_STATS_MCP_EXECUTABLE", str(env_exe))
    cfg = _load(cfg_path)
    assert cfg.executable == str(env_exe)
    assert cfg.executable_source == "env:SPSS_STATS_MCP_EXECUTABLE"


def test_config_missing_executable_falls_back_to_autodetect(
        monkeypatch, tmp_path):
    # config の stats.exe が存在しなくても起動は止めず、自動検出で継続する
    auto_exe = tmp_path / "auto" / "stats.exe"
    auto_exe.parent.mkdir()
    auto_exe.write_text("", encoding="utf-8")
    cfg_path = _write_config(tmp_path)
    data = json.loads(cfg_path.read_text(encoding="utf-8"))
    data["executable"] = str(tmp_path / "gone.exe")
    cfg_path.write_text(json.dumps(data), encoding="utf-8")
    monkeypatch.setattr(config_mod, "find_spss_executable", lambda: auto_exe)
    monkeypatch.delenv("SPSS_STATS_MCP_EXECUTABLE", raising=False)
    cfg = _load(cfg_path)
    assert cfg.executable == str(auto_exe)
    assert cfg.executable_source == "auto-detected"
    assert any(d["rule"] == "executable_not_found" and d["severity"] == "warn"
               for d in cfg.startup_diagnostics)


def test_config_no_executable_anywhere_is_nonfatal(monkeypatch, tmp_path):
    # SPSS 未インストール環境でも load_config は例外を出さない
    # (validate だけでも使えるように。execute は server 側で拒否される)
    cfg_path = _write_config(tmp_path)
    data = json.loads(cfg_path.read_text(encoding="utf-8"))
    data["executable"] = str(tmp_path / "gone.exe")
    cfg_path.write_text(json.dumps(data), encoding="utf-8")
    monkeypatch.setattr(config_mod, "find_spss_executable", lambda: None)
    monkeypatch.delenv("SPSS_STATS_MCP_EXECUTABLE", raising=False)
    cfg = _load(cfg_path)
    assert cfg.executable == ""
    assert cfg.executable_source is None
    assert any(d["rule"] == "executable_not_found" and d["severity"] == "block"
               for d in cfg.startup_diagnostics)


def test_config_relative_audit_log_resolves_against_config_dir(tmp_path):
    # 相対 audit_log は cwd ではなく config.json のあるフォルダ基準
    # (cwd 基準だとクライアントの起動方法次第で場所が変わってしまう)
    cfg_path = _write_config(tmp_path, audit_log="logs/audit.jsonl")
    cfg = _load(cfg_path)
    assert Path(cfg.audit_log) == tmp_path / "logs" / "audit.jsonl"


# --- config: `~` のホームディレクトリ展開(マシン固有パスなしで設定を書ける) ---
def test_config_tilde_paths_expand_to_home():
    tmp = Path(tempfile.mkdtemp())
    cfg = _load(_write_config(
        tmp,
        allowed_directories=[str(tmp), "~/spss-mcp-test-project"],
        audit_log="~/.spss-stats-mcp/logs/audit.jsonl"))
    home = str(Path.home())
    # `~` という名前の相対ディレクトリ扱いにならず、ホーム配下に解決されること
    assert cfg.allowed_directories[1].startswith(home)
    assert "~" not in cfg.allowed_directories[1]
    assert cfg.audit_log.startswith(home)
    assert "~" not in cfg.audit_log


def test_config_tilde_executable_expands():
    # ホームを一時ディレクトリに差し替えて、executable の `~` 展開を検証する
    tmp = Path(tempfile.mkdtemp())
    fake_exe = tmp / "fake_stats.exe"
    fake_exe.write_text("", encoding="utf-8")
    proj = tmp / "proj"
    proj.mkdir()
    cfg_json = {
        "executable": "~/fake_stats.exe",
        "allowed_directories": [str(proj)],
    }
    cfg_path = tmp / "config.json"
    cfg_path.write_text(json.dumps(cfg_json), encoding="utf-8")

    saved = {k: os.environ.get(k) for k in ("USERPROFILE", "HOME")}
    os.environ["USERPROFILE"] = str(tmp)  # Windows の Path.home()
    os.environ["HOME"] = str(tmp)         # POSIX の Path.home()
    try:
        cfg = _load(cfg_path)
    finally:
        for k, v in saved.items():
            if v is None:
                os.environ.pop(k, None)
            else:
                os.environ[k] = v
    assert Path(cfg.executable) == fake_exe


# --- config: 広すぎる allowed_directories は起動時に拒否(fail-fast) ---
def _assert_load_rejected(cfg_path: Path):
    try:
        _load(cfg_path)
        assert False, "広すぎる allowed_directories はエラーになるべき"
    except ValueError:
        pass


def test_reject_drive_root():
    tmp = Path(tempfile.mkdtemp())
    root = Path.cwd().anchor  # "C:\\" や "/"
    _assert_load_rejected(_write_config(tmp, allowed_directories=[root]))


def test_reject_home_directory():
    tmp = Path(tempfile.mkdtemp())
    _assert_load_rejected(
        _write_config(tmp, allowed_directories=[str(Path.home())]))


def test_reject_home_parent():
    tmp = Path(tempfile.mkdtemp())
    _assert_load_rejected(
        _write_config(tmp, allowed_directories=[str(Path.home().parent)]))


def test_reject_windows_system_dirs():
    if sys.platform != "win32" or not os.environ.get("SystemRoot"):
        return  # Windows専用の検査
    tmp = Path(tempfile.mkdtemp())
    _assert_load_rejected(_write_config(
        tmp, allowed_directories=[os.environ["SystemRoot"]]))
    # システム領域の配下も拒否
    _assert_load_rejected(_write_config(
        tmp, allowed_directories=[os.environ["SystemRoot"] + "\\Temp"]))


def test_workspace_resolving_to_home_is_rejected():
    # ホームディレクトリ直下でエージェントを起動した等の事故を fail-fast で防ぐ
    tmp = Path(tempfile.mkdtemp())
    cfg_path = _write_config(tmp, allowed_directories=[WORKSPACE_TOKEN])
    os.environ["SPSS_MCP_WORKSPACE"] = str(Path.home())
    try:
        _assert_load_rejected(cfg_path)
    finally:
        os.environ.pop("SPSS_MCP_WORKSPACE", None)


def test_safe_project_directory_accepted():
    # ホーム配下の通常のプロジェクトフォルダは問題なく通ること
    ensure_safe_sandbox_root(Path(tempfile.mkdtemp()))


if __name__ == "__main__":
    import pytest
    sys.exit(pytest.main([__file__, "-v"]))
