"""
test_safety.py - 安全検査ロジックのユニットテスト

実行: python -m pytest tests/ -v
SPSS本体は不要(静的検査のみテスト)。
"""
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).parent.parent / "src"))

import tempfile
from spss_stats_mcp.safety import (
    PathSandbox, validate_syntax, strip_strings_and_comments)

# テスト用サンドボックス(実在するtempディレクトリ)
TMP = tempfile.mkdtemp()
SB = PathSandbox([TMP])


def check(syntax: str) -> bool:
    return validate_syntax(syntax, SB).ok


# --- 正常系: 一般的な分析シンタックスは通ること ---
def test_normal_analysis_passes():
    assert check("""
GET FILE='data.sav'.
DESCRIPTIVES VARIABLES=age income /STATISTICS=MEAN STDDEV.
FREQUENCIES VARIABLES=gender.
REGRESSION /DEPENDENT=income /METHOD=ENTER age.
EXECUTE.
""")


def test_allowed_absolute_path_passes():
    assert check(f"GET FILE='{TMP}/data.sav'.\nDESCRIPTIVES VARIABLES=ALL.")


# --- 危険コマンドのブロック ---
def test_host_blocked():
    assert not check("HOST COMMAND=['del C:\\important'].")

def test_host_lowercase_blocked():
    assert not check("host command=['whoami'].")

def test_erase_blocked():
    assert not check("ERASE FILE='c:\\temp\\x.sav'.")

def test_erase_abbreviation_blocked():
    # SPSSはコマンドを先頭3文字に省略できる
    assert not check("ERAS FILE='x.sav'.")

def test_begin_program_blocked_by_default():
    assert not check("BEGIN PROGRAM PYTHON3.\nimport os\nEND PROGRAM.")

def test_begin_program_abbreviated_blocked():
    assert not check("BEG PROG PYTHON3.\nimport os\nEND PROGRAM.")

def test_insert_blocked():
    assert not check("INSERT FILE='evil.sps'.")

def test_script_blocked():
    assert not check("SCRIPT 'c:\\evil.wwd'.")

def test_cd_blocked():
    assert not check("CD 'C:\\Windows'.")

def test_macro_obfuscation_blocked():
    assert not check(
        "DEFINE !x() !CONCAT(HO, ST) !ENDDEFINE.\n!x COMMAND=['calc'].")


# --- パスサンドボックス ---
def test_path_outside_sandbox_blocked():
    assert not check("GET FILE='C:\\Windows\\System32\\config\\SAM'.")

def test_path_outside_sandbox_suggests_workspace_fix():
    r = validate_syntax("GET FILE='C:\\Windows\\System32\\config\\SAM'.", SB)
    finding = next(f for f in r.findings if f.rule == "path_outside_sandbox")
    assert "SPSS_MCP_WORKSPACE" in finding.detail
    assert "許可ディレクトリ" in finding.detail

def test_save_outside_sandbox_blocked():
    assert not check("SAVE OUTFILE='C:\\Users\\victim\\out.sav'.")

def test_relative_path_warns_but_passes():
    r = validate_syntax("GET FILE='sub/data.sav'.", SB)
    assert r.ok
    assert any(f.rule == "relative_path" for f in r.findings)


# --- 回避パターン ---
def test_blocked_command_inside_string_is_ok():
    # 文字列リテラル内のHOSTは無害(変数ラベル等)なので通す
    assert check("VARIABLE LABELS x 'HOST name of server'.")

def test_dangerous_after_comment_blocked():
    assert not check("/* comment */ HOST COMMAND=['x'].")

def test_size_limit():
    assert not validate_syntax("X" * 2_000_000, SB).ok


# --- 字句処理 ---
def test_strip_strings():
    clean, lits = strip_strings_and_comments("GET FILE='a''b.sav'. /* c */ FREQ.")
    assert lits == ["a'b.sav"]
    assert "a'b" not in clean and "/*" not in clean


if __name__ == "__main__":
    import pytest
    sys.exit(pytest.main([__file__, "-v"]))
