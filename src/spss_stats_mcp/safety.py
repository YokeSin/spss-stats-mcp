"""
safety.py - SPSS Statistics シンタックスの静的安全検査とパスサンドボックス

このMCPサーバーの中核モジュール。実行前に必ずここを通る。

設計思想:
- 「疑わしきは実行しない (fail-closed)」
- SPSSシンタックスはコマンドの省略形(先頭3文字以上)や
  大文字小文字の揺れがあるため、保守的なプレフィックス一致で判定する
- 文字列リテラル・コメントを除去した上でトークン全体を走査する
  (コマンド先頭だけを見るとマクロ展開などで回避され得るため)
"""

from __future__ import annotations

import os
import re
from dataclasses import dataclass, field
from pathlib import Path


# ---------------------------------------------------------------------------
# デフォルトの危険コマンド定義
# ---------------------------------------------------------------------------
# 理由つきで定義する。validate結果にそのまま理由を返すため。
# キー: SPSSコマンドの正式名(複数語可) / 値: ブロック理由
DEFAULT_BLOCKED_COMMANDS: dict[str, str] = {
    "HOST": "OSコマンドを実行できるため(任意コード実行)",
    "ERASE": "ファイルを削除できるため",
    "PERMISSIONS": "ファイル権限を変更できるため",
    "SCRIPT": "外部スクリプト(Basic/Python)を実行できるため",
    "INSERT": "外部シンタックスファイルを取り込み、検査を回避できるため",
    "INCLUDE": "外部シンタックスファイルを取り込み、検査を回避できるため",
    "CD": "作業ディレクトリを変更しサンドボックスを逸脱できるため",
    "BEGIN PROGRAM": "任意のPython/Rコードを実行できるため",
}

# マクロ機能による難読化(文字列連結でHOST等を組み立てる)を防ぐトークン
DEFAULT_BLOCKED_TOKENS: dict[str, str] = {
    "!UNQUOTE": "マクロでの文字列→コマンド変換による検査回避を防ぐため",
    "!CONCAT": "マクロでのトークン連結による検査回避を防ぐため",
    "!EVAL": "マクロでの動的評価による検査回避を防ぐため",
}

# パスらしき文字列リテラルの判定(\ か / を含む、またはドライブレター)
_PATH_LIKE = re.compile(r"^[A-Za-z]:[\\/]|[\\/]")

# 絶対パス判定(OS非依存):
# Windowsドライブレター(C:\)、UNC(\\server)、POSIX(/usr)のいずれか。
# pathlibのis_absolute()は実行OSに依存するため使わない
# (Linux上でWindows形式パスを検査する場合などに誤判定するため)。
_ABS_PATH = re.compile(r"^([A-Za-z]:[\\/]|\\\\|//|/)")


@dataclass
class Finding:
    """検査で見つかった問題1件"""
    severity: str   # "block"(実行拒否) or "warn"(警告のみ)
    rule: str       # ルール名
    detail: str     # 人間/エージェント向けの説明
    line: int | None = None


@dataclass
class ValidationResult:
    ok: bool
    findings: list[Finding] = field(default_factory=list)

    def to_dict(self) -> dict:
        return {
            "ok": self.ok,
            "findings": [
                {"severity": f.severity, "rule": f.rule,
                 "detail": f.detail, "line": f.line}
                for f in self.findings
            ],
        }


# ---------------------------------------------------------------------------
# パスサンドボックス
# ---------------------------------------------------------------------------
class PathSandbox:
    """allowed_directories 配下のパスのみ許可する。

    シンボリックリンクや ..\\ による逸脱を防ぐため、
    必ず resolve() 後の実パスでプレフィックス比較を行う。
    """

    def __init__(self, allowed_directories: list[str]):
        if not allowed_directories:
            raise ValueError(
                "allowed_directories が空です。安全のため、許可ディレクトリを"
                "最低1つ config.json に設定してください。"
            )
        self.roots = [Path(d).expanduser().resolve() for d in allowed_directories]

    def is_allowed(self, path: str | Path) -> bool:
        try:
            p = Path(path)
            # 相対パスは判定不能なので呼び出し側で絶対化してから渡す前提。
            # 万一相対のまま来たら fail-closed で拒否する。
            if not p.is_absolute():
                return False
            rp = p.resolve()
            return any(rp == root or root in rp.parents for root in self.roots)
        except (OSError, ValueError):
            return False  # 解決できないパスは拒否

    def describe(self) -> list[str]:
        return [str(r) for r in self.roots]


def _path_outside_sandbox_detail(path: str, sandbox: PathSandbox) -> str:
    """許可外パス拒否の説明に、次の修正アクションを含める。"""
    return (
        f"許可ディレクトリ外のパス参照: '{path}'"
        f"(許可: {sandbox.describe()})。"
        "修正候補: データファイルを許可ディレクトリ配下に置く、"
        "シンタックス内のパスを許可ディレクトリ内の絶対パスまたは相対パスに直す、"
        "Bob などで ${workspace} が意図しない場所を指す場合は MCP 設定の env に "
        "SPSS_MCP_WORKSPACE=<プロジェクトルート> を明示してください。"
    )


# ---------------------------------------------------------------------------
# シンタックス字句処理
# ---------------------------------------------------------------------------
def strip_strings_and_comments(text: str) -> tuple[str, list[str]]:
    """文字列リテラルとコメントを除去したテキストと、
    抽出した文字列リテラル一覧を返す。

    対応するSPSSの字句仕様:
    - 文字列: '...' と "..."(引用符の二重化 '' "" によるエスケープ)
    - ブロックコメント: /* ... */
    - 行コメント相当: 行頭の * で始まるコマンド、COMMENT コマンド
      → これらはコマンド単位の除去が難しいため除去せず、
        トークン走査側で無害なトークンとして扱われる(誤検知側に倒す)
    """
    out: list[str] = []
    literals: list[str] = []
    i, n = 0, len(text)
    while i < n:
        ch = text[i]
        if ch in ("'", '"'):
            quote = ch
            j = i + 1
            buf = []
            while j < n:
                if text[j] == quote:
                    if j + 1 < n and text[j + 1] == quote:  # '' エスケープ
                        buf.append(quote)
                        j += 2
                        continue
                    break
                buf.append(text[j])
                j += 1
            literals.append("".join(buf))
            out.append(" ")          # 位置(行番号)を保つため空白で置換
            out.append("\n" * "".join(buf).count("\n"))
            i = j + 1
        elif ch == "/" and i + 1 < n and text[i + 1] == "*":
            j = text.find("*/", i + 2)
            j = n if j == -1 else j + 2
            seg = text[i:j]
            out.append(" " + "\n" * seg.count("\n"))
            i = j
        else:
            out.append(ch)
            i += 1
    return "".join(out), literals


def _tokenize(clean_text: str) -> list[tuple[str, int]]:
    """(大文字化トークン, 行番号) のリストを返す"""
    tokens: list[tuple[str, int]] = []
    for lineno, line in enumerate(clean_text.splitlines(), start=1):
        for m in re.finditer(r"!?[A-Za-z][A-Za-z0-9_$#@.]*", line):
            tokens.append((m.group(0).upper().rstrip("."), lineno))
    return tokens


def _matches_command(token_seq: list[str], command: str) -> bool:
    """トークン列の先頭が、指定コマンド(省略形含む)に一致するか。

    SPSSはコマンドキーワードを先頭3文字以上に省略できるため、
    各語について「3文字以上のプレフィックス一致」で判定する。
    例: 'ERAS' は 'ERASE' に一致 / 'BEG PROG' は 'BEGIN PROGRAM' に一致
    """
    words = command.split()
    if len(token_seq) < len(words):
        return False
    for tok, word in zip(token_seq, words):
        if not (len(tok) >= 3 and word.startswith(tok)) and tok != word:
            return False
    return True


# ---------------------------------------------------------------------------
# メイン検査関数
# ---------------------------------------------------------------------------
def validate_syntax(
    syntax: str,
    sandbox: PathSandbox,
    blocked_commands: dict[str, str] | None = None,
    blocked_tokens: dict[str, str] | None = None,
    allow_begin_program: bool = False,
    max_syntax_bytes: int = 1_000_000,
) -> ValidationResult:
    """SPSSシンタックスを実行せずに静的検査する。

    検査内容:
    1. サイズ上限
    2. 危険コマンド(全トークン走査・省略形対応)
    3. マクロ難読化トークン
    4. パスらしき文字列リテラルのサンドボックス検査(strict)
    """
    blocked_commands = dict(blocked_commands or DEFAULT_BLOCKED_COMMANDS)
    blocked_tokens = dict(blocked_tokens or DEFAULT_BLOCKED_TOKENS)
    if allow_begin_program:
        blocked_commands.pop("BEGIN PROGRAM", None)

    findings: list[Finding] = []

    # 1. サイズ上限(DoS的な巨大入力の拒否)
    if len(syntax.encode("utf-8", errors="replace")) > max_syntax_bytes:
        findings.append(Finding(
            "block", "max_size",
            f"シンタックスが上限({max_syntax_bytes}バイト)を超えています"))
        return ValidationResult(ok=False, findings=findings)

    clean, literals = strip_strings_and_comments(syntax)
    tokens = _tokenize(clean)
    token_strs = [t for t, _ in tokens]

    # 2. 危険コマンド検査:
    #    コマンド先頭だけでなく全トークン位置で照合する(保守的)。
    #    変数名等との誤検知はあり得るが、安全側に倒す方針。
    for idx, (tok, lineno) in enumerate(tokens):
        seq = token_strs[idx: idx + 2]  # 2語コマンドまで対応
        for cmd, reason in blocked_commands.items():
            if _matches_command(seq, cmd):
                findings.append(Finding(
                    "block", "blocked_command",
                    f"禁止コマンド '{cmd}' に一致: '{' '.join(seq[:len(cmd.split())])}'"
                    f"(理由: {reason})。変数名等の誤検知の場合は名称を変更してください。",
                    line=lineno))
                break

    # 3. マクロ難読化トークン
    for tok, lineno in tokens:
        if tok in blocked_tokens:
            findings.append(Finding(
                "block", "blocked_token",
                f"禁止トークン '{tok}'(理由: {blocked_tokens[tok]})",
                line=lineno))

    # 4. パス検査(strict): パスらしきリテラルは全て許可ディレクトリ内であること
    for lit in literals:
        if _PATH_LIKE.search(lit):
            if _ABS_PATH.match(lit):
                # 絶対パス → サンドボックス検査(解決不能なら fail-closed で拒否)
                if not sandbox.is_allowed(Path(lit)):
                    findings.append(Finding(
                        "block", "path_outside_sandbox",
                        _path_outside_sandbox_detail(lit, sandbox)))
            else:
                # 相対パスは working_directory 基準で解決されるため、
                # 実行時に working_directory がサンドボックス内であることを
                # executor 側で保証する。ここでは警告のみ。
                findings.append(Finding(
                    "warn", "relative_path",
                    f"相対パス参照: '{lit}'(作業ディレクトリ基準で解決されます)"))

    ok = not any(f.severity == "block" for f in findings)
    return ValidationResult(ok=ok, findings=findings)
