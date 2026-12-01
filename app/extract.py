"""F-07: PDF、docx、xlsx、txt を位置情報付きテキストに変換する。"""
from __future__ import annotations
from dataclasses import dataclass
from io import BytesIO
from pathlib import Path
import re
from zipfile import ZipFile, BadZipFile

from fastapi import HTTPException

EXTENSIONS = {".pdf": "application/pdf", ".docx": "application/vnd.openxmlformats-officedocument.wordprocessingml.document",
              ".xlsx": "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
              ".txt": "text/plain"}


@dataclass
class Passage:
    location: str
    text: str


def _clean(value: str) -> str:
    value = value.replace("\x00", " ")
    return re.sub(r"[\t ]+", " ", value).strip()


def _safe_office_zip(data: bytes, required: str) -> None:
    try:
        with ZipFile(BytesIO(data)) as z:
            records = z.infolist()
            if len(records) > 3000 or sum(f.file_size for f in records) > 40 * 1024 * 1024:
                raise HTTPException(422, "圧縮展開サイズが大きすぎます")
            for record in records:
                if record.file_size > 10 * 1024 * 1024:
                    raise HTTPException(422, "文書内のファイルが大きすぎます")
                if record.compress_size and record.file_size / record.compress_size > 300:
                    raise HTTPException(422, "不正な圧縮率のファイルです")
            if required not in z.namelist():
                raise HTTPException(422, "ファイル形式と拡張子が一致しません")
    except BadZipFile:
        raise HTTPException(422, "Officeファイルを読み取れません")


def extract(data: bytes, filename: str) -> list[Passage]:
    ext = Path(filename).suffix.lower()
    if ext not in EXTENSIONS:
        raise HTTPException(422, "対応形式はPDF、docx、xlsx、txtです")
    result: list[Passage] = []
    try:
        if ext == ".txt":
            text = data.decode("utf-8-sig", errors="strict")
            result.append(Passage("全文", _clean(text)))
        elif ext == ".pdf":
            if not data.startswith(b"%PDF-"):
                raise HTTPException(422, "PDFの形式が正しくありません")
            from pypdf import PdfReader
            reader = PdfReader(BytesIO(data), strict=True)
            if len(reader.pages) > 150:
                raise HTTPException(422, "PDFは150ページまでです")
            for idx, page in enumerate(reader.pages, 1):
                content = _clean(page.extract_text() or "")
                if content:
                    result.append(Passage(f"p.{idx}", content))
        elif ext == ".docx":
            _safe_office_zip(data, "word/document.xml")
            from docx import Document
            doc = Document(BytesIO(data))
            for idx, paragraph in enumerate(doc.paragraphs, 1):
                if paragraph.text.strip():
                    result.append(Passage(f"段落{idx}", _clean(paragraph.text)))
            for ti, table in enumerate(doc.tables, 1):
                for ri, row in enumerate(table.rows, 1):
                    line = " | ".join(c.text.strip().replace("\n", " ") for c in row.cells)
                    if line.strip(" |"):
                        result.append(Passage(f"表{ti}・行{ri}", _clean(line)))
        elif ext == ".xlsx":
            _safe_office_zip(data, "xl/workbook.xml")
            from openpyxl import load_workbook
            from openpyxl.utils import get_column_letter
            book = load_workbook(BytesIO(data), read_only=True, data_only=True, keep_links=False)
            for sheet in book.worksheets:
                if sheet.max_row > 10000 or sheet.max_column > 100:
                    raise HTTPException(422, "Excelの行数・列数が上限を超えました")
                for ri, row in enumerate(sheet.iter_rows(), 1):
                    populated = [(c.coordinate, str(c.value)) for c in row if c.value is not None]
                    if populated:
                        excerpt = " | ".join(f"{cell}={val}" for cell, val in populated)
                        location = f"{sheet.title}!{populated[0][0]}:{populated[-1][0]}"
                        result.append(Passage(location, _clean(excerpt)))
            book.close()
    except HTTPException:
        raise
    except (ValueError, UnicodeError, OSError, Exception) as exc:
        # 不正な原本の詳細を利用者に表示しない
        raise HTTPException(422, "文書を解析できません。形式と内容を確認してください") from exc
    if not result or not any(p.text.strip() for p in result):
        raise HTTPException(422, "テキストを抽出できません（画像のみのPDFはOCR対象外です）")
    if sum(len(p.text) for p in result) > 1_000_000:
        raise HTTPException(422, "抽出テキストの上限を超えました")
    return result


def chunk_passages(passages: list[Passage], size: int, overlap: int) -> list[Passage]:
    """出典位置を壊さないよう、元の段落・ページ・行単位で分割する。"""
    if size < 100 or not (0 <= overlap < size):
        raise ValueError("チャンク設定が不正です")
    result = []
    for passage in passages:
        text = passage.text
        if not text:
            continue
        position = 0
        while position < len(text):
            # 単純な重複スライド。実践編で段落/トークン考慮の分割に改良する。
            part = text[position:position + size]
            result.append(Passage(passage.location, part))
            if position + size >= len(text):
                break
            position += size - overlap
            if len(result) > 2000:
                raise HTTPException(422, "分割後のチャンク数が上限を超えました")
    return result
