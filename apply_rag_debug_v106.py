#!/usr/bin/env python3
"""RAG v1.0.6 DEBUGログ修正の安全適用ツール。

修正版patchのHunk #9は旧検証printの行数/空白差分に弱い。
その箇所だけ意味上の境界を検証して置換し、他のhunkは既存パッチを使用。
実ファイルは全修正の適用と構文検証が完了するまで一切変更しない。
"""

from __future__ import annotations

import argparse
import ast
import difflib
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
from datetime import datetime

# Hunk #9で置換したい旧ログブロックの開始・終了位置。
START_MARKER = "        # 【検証用】最終的にLLMへ渡すチャンクを確認"
ANSWER_LINE = "        answer = app.state.ollama.answer(question_text, hits)"
END_MARKER = "        # LLMに渡した全候補ではなく、回答文で引用された[資料N]のみを出典にする。"

REPLACEMENT = '''        # 推論時間は回答生成処理だけを計測する。
        started = time.perf_counter()
        answer = app.state.ollama.answer(question_text, hits)
        _rag_debug(request, "llm_generate", model=settings.llm_model, attempt=1,
                   answer_chars=len(answer),
                   elapsed_ms=round((time.perf_counter() - started) * 1000, 1))
        # 本文は別スイッチONのときだけ表示する。
        if _RAG_DEBUG_CONTENT:
            _rag_debug(request, "llm_content", attempt=1, preview=answer[:1000])

'''


def _split_patch(patch_text: str) -> tuple[str, list[str]]:
    lines = patch_text.splitlines(keepends=True)
    indices = [i for i, line in enumerate(lines) if line.startswith('@@ ')]
    if not indices:
        raise ValueError('パッチに差分が見つかりません。指定ファイルを確認してください。')
    header = ''.join(lines[:indices[0]])
    hunks = [''.join(lines[indices[i]:indices[i + 1] if i + 1 < len(indices) else len(lines)])
             for i in range(len(indices))]
    return header, hunks


def _remove_fragile_hunk(patch_text: str) -> str:
    header, hunks = _split_patch(patch_text)
    if not header.startswith('--- a/app/main.py\n+++ b/app/main.py\n'):
        raise ValueError('想定と違うパッチです。main.py以外は変更しません。')
    fragile = [h for h in hunks if START_MARKER.strip() in h]
    if len(fragile) != 1 or len(hunks) != 18:
        raise ValueError('想定と異なるパッチ構成です。安全のため停止します。')
    return header + ''.join(h for h in hunks if h not in fragile)


def _replace_old_debug_block(source: str) -> str:
    if source.count(START_MARKER) != 1 or source.count(END_MARKER) != 1:
        raise ValueError('旧DEBUGログの境界を特定できません。main.py全体の確認が必要です。')
    start = source.index(START_MARKER)
    end = source.index(END_MARKER, start)
    region = source[start:end]
    if region.count(ANSWER_LINE) != 1:
        raise ValueError('回答生成処理が想定と異なります。安全のため停止します。')
    pre, post = region.split(ANSWER_LINE)
    # この範囲には以前追加したprintしかないことを確認し、重要な本体処理を消さない。
    if ('# 【検証用】' not in pre or 'print(' not in pre
            or 'RAG_DEBUG_LLM' not in post or '[RAG DEBUG] LLMの生回答' not in post):
        raise ValueError('既存ログの内容が想定と違います。安全のため停止します。')
    forbidden = ('db.execute(', 'audit(', 'return ', 'raise ', 'await ', 'vector().', 'app.state.ollama.embed(')
    if any(token in region for token in forbidden):
        raise ValueError('ログ範囲に重要な処理が含まれます。安全のため停止します。')
    return source[:start] + REPLACEMENT + source[end:]


def main() -> int:
    parser = argparse.ArgumentParser(description='RAG DEBUG v1.0.6 を安全に適用')
    parser.add_argument('--apply', action='store_true', help='チェック成功時に実ファイルへ反映')
    parser.add_argument('--root', type=Path, default=Path.cwd(), help='RAGプロジェクトのパス（既定: 現在の場所）')
    parser.add_argument('--patch', type=Path, default=Path('rag_debug_toggle_v1_0_6_revised.patch'),
                        help='既存の修正版パッチのパス')
    parser.add_argument('--show-diff', action='store_true', help='差分を表示')
    args = parser.parse_args()

    root = args.root.resolve()
    target = root / 'app/main.py'
    patch_file = args.patch if args.patch.is_absolute() else root / args.patch
    if not target.is_file() or not patch_file.is_file():
        print(f'エラー: app/main.py または {patch_file.name} が見つかりません。', file=sys.stderr)
        return 1
    original = target.read_text(encoding='utf-8')
    if '_rag_debug(request, "llm_generate"' in original:
        print('DEBUGログの適用が既に始まっている可能性があります。二重適用を避けるため停止します。')
        return 1
    try:
        altered_patch = _remove_fragile_hunk(patch_file.read_text(encoding='utf-8'))
        with tempfile.TemporaryDirectory(prefix='rag_debug_check_') as tmp:
            base = Path(tmp)
            (base / 'app').mkdir()
            temp_main = base / 'app/main.py'
            temp_main.write_text(original, encoding='utf-8')
            temp_patch = base / 'remaining.patch'
            temp_patch.write_text(altered_patch, encoding='utf-8')
            # 失敗・部分成功しても一時フォルダ内だけなので本体は安全。
            process = subprocess.run(['patch', '--batch', '-p1', '--fuzz=0', '-i', str(temp_patch)],
                                     cwd=base, capture_output=True, text=True)
            if process.returncode:
                raise ValueError('残り17か所の差分にも不一致がありました。\n' + process.stdout + process.stderr)
            new_text = _replace_old_debug_block(temp_main.read_text(encoding='utf-8'))
            # importすることなく構文を検証。実環境のDBは触らない。
            ast.parse(new_text, filename='app/main.py')
            if args.show_diff:
                diff = difflib.unified_diff(original.splitlines(keepends=True),
                                           new_text.splitlines(keepends=True),
                                           fromfile='app/main.py (現在)', tofile='app/main.py (変更後)')
                sys.stdout.writelines(diff)
            if not args.apply:
                print('OK: 全18か所の変更を検証できました（構文チェック成功）。')
                print('実ファイルは変更していません。適用には --apply を指定してください。')
                return 0

            # 元ファイルを固有名で保存し、編集したファイルを同じディレクトリで原子的に交換。
            stamp = datetime.now().strftime('%Y%m%d_%H%M%S')
            backup = target.with_name(f'main.py.bak_before_debug_{stamp}')
            sequence = 1
            while backup.exists():
                backup = target.with_name(f'main.py.bak_before_debug_{stamp}_{sequence}')
                sequence += 1
            shutil.copy2(target, backup)
            fd, staging_name = tempfile.mkstemp(prefix='.main_py_debug_', dir=target.parent)
            staging = Path(staging_name)
            try:
                with os.fdopen(fd, 'w', encoding='utf-8') as handle:
                    handle.write(new_text)
                shutil.copymode(target, staging)
                os.replace(staging, target)
            finally:
                staging.unlink(missing_ok=True)
            print('OK: DEBUGログ機能を適用しました。')
            print(f'バックアップ: {backup.name}')
            print('RAG_DEBUG=1/0、RAG_DEBUG_CONTENT=1/0 で切り替えられます。')
            return 0
    except (OSError, ValueError, SyntaxError) as error:
        print('安全のため変更せず停止しました:', error, file=sys.stderr)
        return 1


if __name__ == '__main__':
    raise SystemExit(main())
