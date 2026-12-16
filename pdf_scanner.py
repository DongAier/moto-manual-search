import os
import sys
import json
import sqlite3
import fitz  # PyMuPDF
import pytesseract
from PIL import Image
import io
import docx

BASE_DIR = os.path.dirname(os.path.abspath(__file__))
RAW_DIR = os.path.join(BASE_DIR, "pdf_raw")
PROCESSED_DIR = os.path.join(BASE_DIR, "pdf_processed")
DB_PATH = os.path.join(BASE_DIR, "pdf_manuals.db")
TERMS_PATH = os.path.join(BASE_DIR, "terms_map.json")

os.makedirs(RAW_DIR, exist_ok=True)
os.makedirs(PROCESSED_DIR, exist_ok=True)

TERMS_MAP = {}
if os.path.exists(TERMS_PATH):
    try:
        with open(TERMS_PATH, "r", encoding="utf-8") as f:
            TERMS_MAP = json.load(f)
    except Exception:
        pass

def init_db():
    conn = sqlite3.connect(DB_PATH)
    cursor = conn.cursor()
    cursor.execute("""
        CREATE TABLE IF NOT EXISTS manuals (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            filename TEXT UNIQUE,
            total_pages INTEGER DEFAULT 0,
            current_page INTEGER DEFAULT 0,
            status TEXT DEFAULT 'pending',
            processed_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
        )
    """)
    cursor.execute("""
        CREATE VIRTUAL TABLE IF NOT EXISTS page_contents USING fts5(
            manual_id UNINDEXED,
            filename UNINDEXED,
            page_number UNINDEXED,
            raw_text,
            mapped_terms
        )
    """)
    conn.commit()
    conn.close()

def extract_mapped_terms(text):
    text_lower = text.lower()
    matched = set()
    for eng_term, chi_terms in TERMS_MAP.items():
        if eng_term.lower() in text_lower:
            matched.add(f"{eng_term} {chi_terms}")
        else:
            for chi in chi_terms.split():
                if chi in text:
                    matched.add(f"{eng_term} {chi_terms}")
                    break
    return " | ".join(matched)

def process_docx(file_path, filename, manual_id, conn, cursor):
    """同时提取 Word 的段落文本和所有表格结构数据"""
    doc = docx.Document(file_path)
    content_blocks = []

    # 1. 提取所有表格数据（以制表符与管道符对齐）
    for t_idx, table in enumerate(doc.tables):
        table_rows = []
        for row in table.rows:
            row_cells = [cell.text.strip().replace("\n", " ") for cell in row.cells]
            # 过滤完全空白的行并去重单元格
            cleaned_cells = []
            for c in row_cells:
                if not cleaned_cells or c != cleaned_cells[-1]:
                    cleaned_cells.append(c)
            if any(cleaned_cells):
                table_rows.append(" | ".join(cleaned_cells))
        
        if table_rows:
            # 每 15 行表格切分为一页/一段落，便于展示
            chunk_size = 15
            for i in range(0, len(table_rows), chunk_size):
                chunk = table_rows[i:i + chunk_size]
                content_blocks.append("\n".join(chunk))

    # 2. 提取普通段落
    paras = [p.text.strip() for p in doc.paragraphs if p.text.strip()]
    if paras:
        chunk_size = 10
        for i in range(0, len(paras), chunk_size):
            content_blocks.append("\n".join(paras[i:i + chunk_size]))

    if not content_blocks:
        content_blocks = ["(文档未包含可读取的文字或表格)"]

    total_pages = len(content_blocks)
    cursor.execute("UPDATE manuals SET total_pages = ?, current_page = 0, status = 'processing' WHERE id = ?", (total_pages, manual_id))
    conn.commit()

    for idx, text in enumerate(content_blocks):
        page_num = idx + 1
        mapped_terms = extract_mapped_terms(text)
        cursor.execute("""
            INSERT INTO page_contents (manual_id, filename, page_number, raw_text, mapped_terms)
            VALUES (?, ?, ?, ?, ?)
        """, (manual_id, filename, page_num, text, mapped_terms))
        cursor.execute("UPDATE manuals SET current_page = ? WHERE id = ?", (page_num, manual_id))
        conn.commit()

def process_pdf(file_path, filename, manual_id, conn, cursor):
    doc = fitz.open(file_path)
    total_pages = len(doc)
    cursor.execute("UPDATE manuals SET total_pages = ?, current_page = 0, status = 'processing' WHERE id = ?", (total_pages, manual_id))
    conn.commit()
    
    for page_idx in range(total_pages):
        page = doc[page_idx]
        page_num = page_idx + 1
        
        # 提取结构化纯文本
        text = page.get_text("text").strip()
        if len(text) < 20:
            pix = page.get_pixmap(dpi=200)
            img = Image.open(io.BytesIO(pix.tobytes("png")))
            text = pytesseract.image_to_string(img, lang="chi_sim+eng").strip()
            
        mapped_terms = extract_mapped_terms(text)
        cursor.execute("""
            INSERT INTO page_contents (manual_id, filename, page_number, raw_text, mapped_terms)
            VALUES (?, ?, ?, ?, ?)
        """, (manual_id, filename, page_num, text, mapped_terms))
        cursor.execute("UPDATE manuals SET current_page = ? WHERE id = ?", (page_num, manual_id))
        conn.commit()
    doc.close()

def process_single_file(file_path):
    filename = os.path.basename(file_path)
    conn = sqlite3.connect(DB_PATH)
    cursor = conn.cursor()
    
    cursor.execute("SELECT id, status FROM manuals WHERE filename = ?", (filename,))
    row = cursor.fetchone()
    if row and row[1] == 'completed':
        conn.close()
        return

    try:
        if not row:
            cursor.execute("INSERT INTO manuals (filename, status) VALUES (?, 'processing')", (filename,))
            manual_id = cursor.lastrowid
        else:
            manual_id = row[0]
            cursor.execute("UPDATE manuals SET status = 'processing' WHERE id = ?", (manual_id,))
        conn.commit()
        
        ext = os.path.splitext(filename)[1].lower()
        if ext == ".pdf":
            process_pdf(file_path, filename, manual_id, conn, cursor)
        elif ext in [".docx", ".doc"]:
            process_docx(file_path, filename, manual_id, conn, cursor)
            
        cursor.execute("UPDATE manuals SET status = 'completed' WHERE id = ?", (manual_id,))
        conn.commit()
        
        dest_path = os.path.join(PROCESSED_DIR, filename)
        if os.path.exists(dest_path):
            os.remove(dest_path)
        os.rename(file_path, dest_path)
        
    except Exception as e:
        print(f"[!] 处理出错 {filename}: {e}")
        cursor.execute("UPDATE manuals SET status = 'error' WHERE filename = ?", (filename,))
        conn.commit()
    finally:
        conn.close()

def scan_and_ingest():
    init_db()
    valid_exts = (".pdf", ".docx", ".doc")
    files = [f for f in os.listdir(RAW_DIR) if f.lower().endswith(valid_exts)]
    for f in sorted(files):
        full_path = os.path.join(RAW_DIR, f)
        process_single_file(full_path)

if __name__ == "__main__":
    scan_and_ingest()
