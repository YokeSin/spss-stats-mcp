"""test_server_failsoft.py - 設定不備でもサーバーが起動し続けることのテスト

IBM Bob で起きた事故の回帰テスト:
かつては config.json が見つからない/壊れていると server モジュールの
import 時に例外で落ち、MCP クライアントからは「ツールが登録されない」
("Tool does not exist")ようにしか見えなかった。

現在の仕様:
- どんな設定不備でも import は成功し、ツールは必ず登録される(fail-soft 起動)
- 設定が無効な間、ツールは config_error と直し方を応答する(fail-closed 実行)
- 設定を直せば、サーバー再起動なしで次の呼び出しから復帰する

実行: python -m pytest tests/ -v(SPSS 本体は不要)
"""
import importlib
import json
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).parent.parent / "src"))

from spss_stats_mcp import config as config_mod


def _reload_server(monkeypatch, config_path: Path):
    """指定した config で server モジュールを新規起動相当に再初期化する"""
    monkeypatch.setenv("SPSS_STATS_MCP_CONFIG", str(config_path))
    monkeypatch.delenv("SPSS_MCP_WORKSPACE", raising=False)
    monkeypatch.delenv("SPSS_STATS_MCP_EXECUTABLE", raising=False)
    import spss_stats_mcp.server as server
    return importlib.reload(server)


def _write_valid_config(tmp_path: Path) -> Path:
    fake_exe = tmp_path / "stats.exe"
    fake_exe.write_text("", encoding="utf-8")
    proj = tmp_path / "proj"
    proj.mkdir(exist_ok=True)
    cfg_file = tmp_path / "config.json"
    cfg_file.write_text(json.dumps({
        "executable": str(fake_exe),
        "allowed_directories": [str(proj)],
        "audit_log": None,
    }), encoding="utf-8")
    return cfg_file


def test_broken_config_does_not_kill_import(monkeypatch, tmp_path):
    # JSON 構文エラーの config でも import(=サーバー起動)は成功すること
    bad = tmp_path / "config.json"
    bad.write_text("{ これは JSON ではない", encoding="utf-8")
    server = _reload_server(monkeypatch, bad)

    assert server.CFG is None  # 設定は無効のまま
    # ツールは登録され、原因と直し方を応答する
    info = server.get_spss_mcp_info()
    assert info["status"] == "config_error"
    assert info["reason"]
    assert info["config_search_paths"]
    assert "fix" in info

    result = server.execute_spss_syntax(syntax="DESCRIPTIVES VARIABLES=x.")
    assert result["status"] == "config_error"  # fail-closed: 実行されない

    v = server.validate_spss_syntax(syntax="DESCRIPTIVES VARIABLES=x.")
    assert v["ok"] is False
    assert any(f["rule"] == "config" for f in v["findings"])


def test_recovers_after_config_fixed_without_restart(monkeypatch, tmp_path):
    # 壊れた config で起動 → ファイルを修復 → 再起動なしで次の呼び出しから復帰
    cfg_file = tmp_path / "config.json"
    cfg_file.write_text("{ broken", encoding="utf-8")
    server = _reload_server(monkeypatch, cfg_file)
    assert server.get_spss_mcp_info()["status"] == "config_error"

    _write_valid_config(tmp_path)  # 同じパスに正しい config を書き直す
    info = server.get_spss_mcp_info()
    assert info["status"] == "ok"
    assert server.CFG is not None
    assert info["allowed_directories"]


def test_execute_refuses_when_no_executable(monkeypatch, tmp_path):
    # stats.exe がどこにも無い環境: 起動は成功し validate は使えるが、
    # execute は config_error で拒否されること(fail-closed)
    cfg_file = _write_valid_config(tmp_path)
    data = json.loads(cfg_file.read_text(encoding="utf-8"))
    data["executable"] = str(tmp_path / "gone.exe")
    cfg_file.write_text(json.dumps(data), encoding="utf-8")
    monkeypatch.setattr(config_mod, "find_spss_executable", lambda: None)
    server = _reload_server(monkeypatch, cfg_file)

    info = server.get_spss_mcp_info()
    assert info["status"] == "executable_not_found"
    assert info["executable"] is None

    v = server.validate_spss_syntax(syntax="DESCRIPTIVES VARIABLES=x.")
    assert v["ok"] is True  # 安全検査は stats.exe なしでも使える

    result = server.execute_spss_syntax(syntax="DESCRIPTIVES VARIABLES=x.")
    assert result["status"] == "config_error"
    assert "stats.exe" in result["reason"]


def test_defaults_boot_without_any_config(monkeypatch, tmp_path):
    # config.json が全探索場所に無くても、既定値で起動して status: ok になること
    fake_exe = tmp_path / "stats.exe"
    fake_exe.write_text("", encoding="utf-8")
    ws = tmp_path / "proj"
    ws.mkdir()
    monkeypatch.setattr(config_mod, "find_config_path", lambda: None)
    monkeypatch.setenv("SPSS_STATS_MCP_EXECUTABLE", str(fake_exe))
    monkeypatch.setenv("SPSS_MCP_WORKSPACE", str(ws))
    monkeypatch.delenv("SPSS_STATS_MCP_CONFIG", raising=False)
    import spss_stats_mcp.server as server
    server = importlib.reload(server)

    info = server.get_spss_mcp_info()
    assert info["status"] == "ok"
    assert info["config_source"] == "defaults"
    assert info["config_path"] is None
    assert info["workspace"] == str(ws.resolve())
