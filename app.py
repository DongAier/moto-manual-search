import glob
import html
import io
import json
import os
import re
import sqlite3
import subprocess

import fitz  # PyMuPDF
from PIL import Image
from flask import Flask, jsonify, redirect, render_template_string, request, send_from_directory, url_for

BASE_DIR = os.path.dirname(os.path.abspath(__file__))
DB_PATH = os.path.join(BASE_DIR, "pdf_manuals.db")
RAW_DIR = os.path.join(BASE_DIR, "pdf_raw")
PROCESSED_DIR = os.path.join(BASE_DIR, "pdf_processed")
BG_DIR = os.path.join(BASE_DIR, "backgrounds")
PAGE_CACHE_DIR = os.path.join(BASE_DIR, "page_cache")
SCANNER_SCRIPT = os.path.join(BASE_DIR, "pdf_scanner.py")
TERMS_PATH = os.path.join(BASE_DIR, "terms_map.json")
ADMIN_KEY = os.environ.get("MANUAL_ADMIN_KEY", "").strip()

_TERMS_CACHE = {"mtime": 0.0, "groups": []}

app = Flask(__name__)
os.makedirs(RAW_DIR, exist_ok=True)
os.makedirs(PROCESSED_DIR, exist_ok=True)
os.makedirs(BG_DIR, exist_ok=True)
os.makedirs(PAGE_CACHE_DIR, exist_ok=True)


def get_synonym_groups():
    """热加载 terms_map.json，每组返回 [官方英文词, 中文俗称1, 中文俗称2, ...]。"""
    try:
        mtime = os.path.getmtime(TERMS_PATH)
    except OSError:
        return []
    if mtime != _TERMS_CACHE["mtime"]:
        try:
            with open(TERMS_PATH, "r", encoding="utf-8") as f:
                data = json.load(f)
            groups = []
            for eng, chi_str in data.items():
                words = [eng.strip()] + [w.strip() for w in str(chi_str).split() if w.strip()]
                dedup = []
                for w in words:
                    if w and w not in dedup:
                        dedup.append(w)
                if dedup:
                    groups.append(dedup)
            _TERMS_CACHE["mtime"] = mtime
            _TERMS_CACHE["groups"] = groups
        except Exception:
            pass
    return _TERMS_CACHE["groups"]


def expand_single_token(token):
    """将单个关键词通过近义词库展开（原词排首位，最多取 10 个相关词）。"""
    q = (token or "").strip()
    if not q:
        return []
    q_low = q.lower()
    expanded = [q]
    seen_low = {q_low}
    for grp in get_synonym_groups():
        matched = False
        for term in grp:
            t_low = term.lower()
            if q_low == t_low or (len(q_low) >= 2 and (q_low in t_low or (len(t_low) >= 2 and t_low in q_low))):
                matched = True
                break
        if matched:
            for term in grp:
                t_low = term.lower()
                if t_low not in seen_low:
                    seen_low.add(t_low)
                    expanded.append(term)
                    if len(expanded) >= 10:
                        return expanded
    return expanded


def expand_query_tokens(query):
    """支持空格多词组合查询，每个词分别近义词展开；返回 (token_groups, all_terms)。"""
    raw_tokens = [t.strip() for t in re.split(r"\s+", (query or "").strip()) if t.strip()]
    token_groups = []
    all_terms = []
    seen = set()
    for tok in raw_tokens[:4]:
        grp = expand_single_token(tok)
        token_groups.append(grp)
        for t in grp:
            tl = t.lower()
            if tl not in seen:
                seen.add(tl)
                all_terms.append(t)
    return token_groups, all_terms


def extract_glue_and_material(text):
    """从文本中识别螺纹胶/润滑要求与螺丝/垫片材质。"""
    glue_hits = []
    glue_rules = [
        (r"(LOCK\s*\d+|乐泰\s*\d*|Loctite\s*\d*|螺纹锁固[胶剂]|预涂螺纹胶|中强度螺纹胶|高强度螺纹胶)", None),
        (r"(油脂\s*[A-Z]?|润滑脂|黄油|二硫化钼|涂机油|Grease|MOLYKOTE)", None),
        (r"(更换全新|不可重复使用|一次性|新垫圈|New\s*gasket|Replace)", "需换新件"),
        (r"(角度法|拧紧\s*\d+\s*\+\s*\d+°|\+\s*\d+°)", "角度法紧固"),
    ]
    for pat, label in glue_rules:
        m = re.search(pat, text, re.I)
        if m:
            val = label if label else m.group(1).strip()
            if val not in glue_hits:
                glue_hits.append(val)

    mat_hits = []
    mat_rules = [
        (r"(钛合金|烧钛|Ti\b)", "钛合金"),
        (r"(不锈钢|304|A2-70)", "不锈钢"),
        (r"(铜垫|铝垫|铜/铝垫|铜制|紫铜)", "铜/铝垫片"),
        (r"(铝合金|铝制|Al\b)", "铝合金"),
        (r"(高强度钢|10\.9级|12\.9级|8\.8级|碳钢)", "高强度钢"),
    ]
    for pat, label in mat_rules:
        if re.search(pat, text, re.I) and label not in mat_hits:
            mat_hits.append(label)

    return (" / ".join(glue_hits) if glue_hits else "-"), (" / ".join(mat_hits) if mat_hits else "-")


def validate_torque_sanity(spec_str, torque_val, part_name, raw_line):
    """物理范围防呆校验：识别 OCR 规格粘连、超量程离谱扭矩、未换算单位或明显机翻错字。"""
    warnings = []

    bad_m = re.search(r"(?:^|[^A-Za-z])M(\d{2,})", spec_str or "", re.I)
    if bad_m and int(bad_m.group(1)) > 36:
        warnings.append(f"疑似 OCR 规格粘连错位（M{bad_m.group(1)}），请点右侧核对扫描原图")

    if re.search(r"(柠紧|担矩|Terque|To\s*rque|12Me|12M\d+)", raw_line or "", re.I):
        warnings.append("检测到扫描件 OCR 错字（如 柠紧/担矩），请以扫描原图为准")

    if re.search(r"(in[·\s-]?lb|英寸磅)", torque_val or "", re.I):
        nums = [float(x) for x in re.findall(r"\d+(?:\.\d+)?", torque_val)]
        if nums:
            nm_est = round(nums[0] * 0.113, 1)
            warnings.append(f"注意单位为英寸磅 (in·lb)，约合 {nm_est} N·m，切勿直接按牛米拧！")

    m_size = re.search(r"\bM(\d{1,2})\b", spec_str or "", re.I)
    if not m_size:
        m_size = re.search(r"\bM(\d{1,2})[×x\*]", spec_str or "", re.I)

    if m_size and not re.search(r"(角度|°|阶段|\d+\))", torque_val or ""):
        dia = int(m_size.group(1))
        clean_t = re.sub(r"\([^)]*\)", "", torque_val or "")
        t_nums = [float(x) for x in re.findall(r"\d+(?:\.\d+)?", clean_t)]
        if t_nums:
            val = t_nums[0]
            limits = {
                4: (0.5, 6.0),
                5: (1.5, 15.0),
                6: (3.0, 26.0),
                8: (6.0, 58.0),
                10: (15.0, 115.0),
                12: (25.0, 165.0),
            }
            if dia in limits:
                lo, hi = limits[dia]
                if val > hi or val < lo:
                    warnings.append(
                        f"M{dia} 常见扭矩约 {lo:g}~{hi:g} N·m，当前识别为 {val:g}，疑似单位/小数点错误，请核对原图！"
                    )

    return warnings


def extract_row_fields(line):
    """把表格行或半结构化 OCR 文本行拆解为修车核心 5 要素。"""
    raw_cols = [c.strip() for c in line.split(" | ")]
    orig_page_ref = ""

    if len(raw_cols) >= 6:
        part_name = raw_cols[0]
        spec_str = raw_cols[2] or "-"
        torque_val = raw_cols[3] or "-"
        orig_page_ref = raw_cols[5]
        notes = []
        if raw_cols[4]:
            notes.append(raw_cols[4])
        if raw_cols[1] and raw_cols[1] != "-":
            notes.append(f"原机翻: {raw_cols[1]}")
        note_str = " | ".join(notes) if notes else "-"
    elif len(raw_cols) == 5:
        part_name = raw_cols[0]
        spec_str = raw_cols[1] or "-"
        torque_val = raw_cols[2] or "-"
        orig_page_ref = raw_cols[4]
        note_str = raw_cols[3] or "-"
    elif len(raw_cols) == 4:
        part_name = raw_cols[0]
        spec_str = raw_cols[1] or "-"
        torque_val = raw_cols[2] or "-"
        note_str = raw_cols[3] or "-"
    else:
        part_name = raw_cols[0] if raw_cols else "-"
        spec_str = "-"
        torque_val = "-"
        notes = []
        for col in raw_cols[1:]:
            if not col:
                continue
            if re.search(r"(N[·\s-]?m|kgf|牛米|牛顿米|角度|\d+\s*~\s*\d+|初拧|终拧|\+\d+°)", col, re.I) and torque_val == "-":
                torque_val = col
            elif re.search(r"(M\d+|\d+\s*[×x]\s*M\d+|颗|组|片)", col, re.I) and spec_str == "-":
                spec_str = col
            else:
                notes.append(col)
        note_str = " | ".join(notes) if notes else "-"

    if len(raw_cols) == 1:
        m_spec = re.search(r"(\d+\s*[×x]\s*M\d+(?:[×x]\d+(?:\.\d+)?)?|M\d+(?:[×x]\d+(?:\.\d+)?)?)", line, re.I)
        if m_spec:
            spec_str = m_spec.group(1).strip()
        m_torq = re.search(r"(\d+(?:\.\d+)?(?:\s*[~-]\s*\d+(?:\.\d+)?)?\s*(?:N[·\s-]?m|kgf[·\s-]?m|ft[·\s-]?lb|in[·\s-]?lb|牛顿?米)(?:\s*\+\s*\d+°)?)", line, re.I)
        if m_torq:
            torque_val = m_torq.group(1).strip()

    glue_str, mat_str = extract_glue_and_material(line)
    warnings = validate_torque_sanity(spec_str, torque_val, part_name, line)
    return {
        "part_name": part_name,
        "spec_str": spec_str,
        "torque_val": torque_val,
        "glue_str": glue_str,
        "mat_str": mat_str,
        "note_str": note_str,
        "orig_page_ref": orig_page_ref,
        "warnings": warnings,
    }


def is_header_row(line):
    return bool(re.match(r"^(部件规范中文名称|规范标准中文名称|部件名称|零件名称)\s*\|", line.strip()))


def parse_result_item(filename, page_num, raw_text, query, expanded_terms=None):
    """解析单页命中内容，区分『含参数干货』与『纯名词提及』，干货置顶。"""
    terms = [t.strip() for t in (expanded_terms or ([query] if query.strip() else [])) if t and t.strip()]
    terms_sorted = sorted(set(terms), key=len, reverse=True)
    pattern = re.compile("(" + "|".join(re.escape(t) for t in terms_sorted) + ")", re.IGNORECASE) if terms_sorted else re.compile(r"")
    lines = raw_text.split("\n")

    hit_lines = [l.strip() for l in lines if l.strip() and not is_header_row(l) and (pattern.search(l) if terms_sorted else True)]
    if not hit_lines:
        hit_lines = [l.strip() for l in lines if l.strip() and not is_header_row(l)][:3]

    is_pdf = filename.lower().endswith(".pdf")
    useful_items = []
    plain_items = []

    for line in hit_lines:
        fields = extract_row_fields(line)
        has_spec = fields["spec_str"] not in ("", "-", "无")
        has_torque = fields["torque_val"] not in ("", "-", "无")

        def hl(txt):
            esc = html.escape(txt or "-")
            return pattern.sub(r'<span class="highlight-word">\1</span>', esc) if terms_sorted else esc

        if " | " in line or has_spec or has_torque:
            score = (3 if (has_spec and has_torque) else (2 if (has_spec or has_torque) else 1))
            useful_items.append({
                "is_table": True,
                "score": score,
                "filename": filename,
                "is_pdf": is_pdf,
                "page_num": page_num,
                "orig_page_ref": fields["orig_page_ref"],
                "part_html": hl(fields["part_name"]),
                "spec_html": hl(fields["spec_str"]),
                "torque_html": hl(fields["torque_val"]),
                "glue_html": hl(fields["glue_str"]),
                "mat_html": hl(fields["mat_str"]),
                "note_html": hl(fields["note_str"]),
                "warnings": fields["warnings"],
            })
        else:
            plain_items.append({
                "is_table": False,
                "score": 0,
                "filename": filename,
                "is_pdf": is_pdf,
                "page_num": page_num,
                "formatted_text": hl(line),
                "warnings": fields["warnings"],
            })

    return useful_items, plain_items


def get_active_manuals():
    """读取当前仍在库里的有效手册列表（供车型下拉筛选）。"""
    if not os.path.exists(DB_PATH):
        return []
    try:
        conn = sqlite3.connect(DB_PATH)
        rows = conn.execute("SELECT filename, COALESCE(total_pages, 0) FROM manuals ORDER BY id DESC").fetchall()
        conn.close()
        return [{"filename": r[0], "total_pages": r[1], "is_pdf": r[0].lower().endswith(".pdf")} for r in rows]
    except Exception:
        return []


def find_pdf_path(filename):
    for d in (PROCESSED_DIR, RAW_DIR):
        p = os.path.join(d, filename)
        if os.path.exists(p) and filename.lower().endswith(".pdf"):
            return p
    return None


@app.route("/api/page_image/<path:filename>/<int:page_num>", methods=["GET"])
def get_page_image(filename, page_num):
    """按需将 PDF 扫描页渲染为宽 1600px、JPEG q82 轻压缩原图并缓存（不臃肿且清晰）。"""
    safe_name = os.path.basename(filename)
    pdf_path = find_pdf_path(safe_name)
    if not pdf_path:
        return jsonify({"success": False, "msg": "PDF 文件不存在"}), 404

    cache_key = f"{safe_name}_p{page_num}.jpg"
    cache_abs = os.path.join(PAGE_CACHE_DIR, cache_key)
    if not os.path.exists(cache_abs):
        try:
            doc = fitz.open(pdf_path)
            if page_num < 1 or page_num > len(doc):
                doc.close()
                return jsonify({"success": False, "msg": "页码越界"}), 404
            page = doc[page_num - 1]
            pix = page.get_pixmap(matrix=fitz.Matrix(2.0, 2.0))
            img = Image.open(io.BytesIO(pix.tobytes("png"))).convert("RGB")
            if img.width > 1600:
                ratio = 1600.0 / img.width
                img = img.resize((1600, int(img.height * ratio)), Image.Resampling.LANCZOS)
            img.save(cache_abs, format="JPEG", quality=82, optimize=True)
            doc.close()
        except Exception as e:
            return jsonify({"success": False, "msg": str(e)}), 500

    return send_from_directory(PAGE_CACHE_DIR, cache_key, mimetype="image/jpeg")


@app.route("/api/page_source", methods=["GET"])
def get_page_source():
    """通用原文核对接口：点击页码返回该页完整原文（PDF 同时附带轻压缩原图链接）。"""
    fn = os.path.basename((request.args.get("filename") or "").strip())
    try:
        page_num = int(request.args.get("page") or "1")
    except ValueError:
        return jsonify({"success": False, "msg": "页码无效"}), 400

    if not fn or not os.path.exists(DB_PATH):
        return jsonify({"success": False, "msg": "参数或数据库无效"}), 404

    try:
        conn = sqlite3.connect(DB_PATH)
        row = conn.execute(
            "SELECT raw_text FROM page_contents WHERE filename = ? AND page_number = ? LIMIT 1",
            (fn, page_num),
        ).fetchone()
        m_row = conn.execute(
            "SELECT COALESCE(total_pages, 0) FROM manuals WHERE filename = ? LIMIT 1",
            (fn,),
        ).fetchone()
        conn.close()
    except Exception as e:
        return jsonify({"success": False, "msg": str(e)}), 500

    if not row:
        return jsonify({"success": False, "msg": f"未找到 {fn} 第 {page_num} 页的原文记录"}), 404

    is_pdf = bool(find_pdf_path(fn))
    total_pages = int(m_row[0]) if m_row else 0
    return jsonify({
        "success": True,
        "filename": fn,
        "page": page_num,
        "total_pages": total_pages,
        "is_pdf": is_pdf,
        "image_url": f"/api/page_image/{fn}/{page_num}" if is_pdf else "",
        "raw_text": row[0] or "",
    })


HTML_TEMPLATE = """<!DOCTYPE html>
<html lang="zh-CN">
<head>
  <meta charset="UTF-8">
  <meta name="viewport" content="width=device-width, initial-scale=1.0">
  <title>机车维修手册 & 扭矩/爆炸图智能速查系统</title>
  <style>
    * { box-sizing: border-box; }
    body {
      font-family: -apple-system, BlinkMacSystemFont, "Segoe UI", Roboto, "PingFang SC", sans-serif;
      max-width: 1180px; margin: 0 auto; padding: 20px 14px 60px;
      color: #2c3e50; background-color: #1a1f29; background-size: cover; background-position: center; background-attachment: fixed;
      min-height: 100vh;
    }
    .header-bar {
      display: flex; justify-content: space-between; align-items: center; flex-wrap: wrap; gap: 10px;
      margin-bottom: 16px; background: rgba(255,255,255,0.94); padding: 14px 20px; border-radius: 12px;
      box-shadow: 0 4px 16px rgba(0,0,0,0.12);
    }
    .header-bar h2 { margin: 0; font-size: 20px; }
    .theme-selector { display: flex; gap: 6px; flex-wrap: wrap; align-items: center; font-size: 12px; }
    .theme-btn { padding: 5px 10px; border: 1px solid #d1d5db; border-radius: 6px; background: #fff; cursor: pointer; font-size: 12px; }
    .card {
      background: rgba(255,255,255,0.96); padding: 20px; border-radius: 12px;
      box-shadow: 0 6px 22px rgba(0,0,0,0.14); margin-bottom: 18px;
    }
    .search-grid {
      display: grid; grid-template-columns: 200px 210px 1fr 120px; gap: 10px; align-items: center;
    }
    @media (max-width: 860px) { .search-grid { grid-template-columns: 1fr; } }
    select, input[type="text"], input[type="password"] {
      width: 100%; padding: 11px 12px; border: 2px solid #d1d5db; border-radius: 8px; font-size: 14px; outline: none; background: #fff;
    }
    select:focus, input[type="text"]:focus { border-color: #2563eb; }
    .btn-search {
      width: 100%; padding: 12px 16px; background: #2563eb; color: #fff; border: none; border-radius: 8px;
      font-size: 15px; font-weight: 700; cursor: pointer;
    }
    .btn-search:hover { background: #1d4ed8; }
    .quick-bar { display: flex; gap: 6px; flex-wrap: wrap; margin-top: 10px; align-items: center; font-size: 12px; color: #64748b; }
    .quick-chip {
      padding: 4px 10px; border-radius: 999px; background: #f1f5f9; border: 1px solid #cbd5e1; color: #1e293b;
      text-decoration: none; font-size: 12px; font-weight: 600;
    }
    .quick-chip:hover { background: #e0ecff; border-color: #2563eb; color: #1d4ed8; }
    .conv-bar {
      margin-top: 12px; padding: 8px 12px; background: #f8fafc; border: 1px solid #e2e8f0; border-radius: 8px;
      display: flex; align-items: center; gap: 10px; flex-wrap: wrap; font-size: 12.5px;
    }
    .torque-grid { display: flex; flex-direction: column; gap: 12px; margin-top: 14px; }
    .torque-card {
      background: #fff; border: 1px solid #e2e8f0; border-left: 5px solid #2563eb; border-radius: 10px; padding: 14px 16px;
      box-shadow: 0 2px 6px rgba(0,0,0,0.03);
    }
    .torque-card.has-warn { border-left-color: #dc2626; background: #fffafa; }
    .card-meta-line {
      display: flex; justify-content: space-between; align-items: center; flex-wrap: wrap; gap: 8px;
      font-size: 12px; color: #64748b; margin-bottom: 10px; padding-bottom: 6px; border-bottom: 1px dashed #e2e8f0;
    }
    .page-link-btn {
      display: inline-flex; align-items: center; gap: 4px; padding: 4px 10px; border-radius: 6px;
      background: #eff6ff; border: 1px solid #bfdbfe; color: #1d4ed8; font-weight: 700; font-size: 12px; cursor: pointer; text-decoration: none;
    }
    .page-link-btn:hover { background: #dbeafe; }
    .card-body-5 {
      display: grid; grid-template-columns: 1.7fr 1.1fr 1.15fr 1.35fr 0.95fr; gap: 10px; align-items: start;
    }
    @media (max-width: 860px) { .card-body-5 { grid-template-columns: 1fr 1fr; } }
    .col-label { font-size: 11px; color: #94a3b8; font-weight: 700; margin-bottom: 3px; }
    .val-part { font-size: 14.5px; font-weight: 700; color: #0f172a; }
    .val-spec { font-size: 13px; font-family: monospace; color: #0369a1; background: #e0f2fe; padding: 3px 7px; border-radius: 5px; display: inline-block; font-weight: 700; }
    .val-torque { font-size: 15px; font-weight: 800; color: #c2410c; background: #ffedd5; border: 1px solid #fdba74; padding: 3px 9px; border-radius: 6px; display: inline-block; }
    .val-glue { font-size: 12.5px; color: #334155; }
    .warn-banner {
      margin-top: 8px; padding: 7px 10px; border-radius: 6px; background: #fef2f2; border: 1px solid #fecaca;
      color: #b91c1c; font-size: 12px; font-weight: 600;
    }
    .exploded-grid {
      display: grid; grid-template-columns: repeat(auto-fill, minmax(290px, 1fr)); gap: 14px; margin-top: 14px;
    }
    .exploded-card {
      background: #fff; border: 1px solid #cbd5e1; border-radius: 10px; overflow: hidden; cursor: pointer;
      box-shadow: 0 3px 10px rgba(0,0,0,0.06);
    }
    .exploded-card img { width: 100%; height: 220px; object-fit: cover; object-position: top; display: block; border-bottom: 1px solid #e2e8f0; }
    .highlight-word { background: #fde047; color: #000; font-weight: 700; padding: 0 3px; border-radius: 3px; }
    table.manage-table { width: 100%; border-collapse: collapse; margin-top: 12px; }
    table.manage-table th, table.manage-table td { border: 1px solid #e2e8f0; padding: 9px 12px; font-size: 13px; text-align: left; }
    table.manage-table th { background: #f8fafc; }
    .progress-box { width: 100%; background: #e2e8f0; border-radius: 4px; overflow: hidden; height: 14px; }
    .progress-bar { background: #16a34a; height: 100%; color: #fff; font-size: 10px; line-height: 14px; text-align: center; }
    .status-tag { padding: 2px 8px; border-radius: 4px; font-size: 12px; font-weight: 700; }
    .status-completed { background: #dcfce7; color: #166534; }
    .status-processing { background: #fef9c3; color: #854d0e; }
    .btn-danger { background: #dc2626; color: #fff; border: none; padding: 5px 10px; border-radius: 5px; cursor: pointer; font-size: 12px; }
    .modal-bg { position: fixed; inset: 0; background: rgba(15,23,42,0.82); display: none; align-items: center; justify-content: center; padding: 16px; z-index: 99; }
    .modal-box { background: #fff; border-radius: 12px; width: 100%; max-width: 960px; max-height: 92vh; display: flex; flex-direction: column; overflow: hidden; }
    .modal-hd { padding: 12px 16px; border-bottom: 1px solid #e2e8f0; display: flex; justify-content: space-between; align-items: center; gap: 10px; flex-wrap: wrap; }
    .modal-bd { flex: 1; overflow: auto; padding: 12px; background: #f1f5f9; text-align: center; }
    .modal-bd img { max-width: 100%; border-radius: 6px; box-shadow: 0 4px 16px rgba(0,0,0,0.15); }
  </style>
</head>
<body id="page-body">
  <div class="header-bar">
    <h2>🔧 机车维修手册 · 螺丝/扭矩/爆炸图速查</h2>
    <div class="theme-selector">
      <span>壁纸:</span>
      <button class="theme-btn" onclick="setTheme('dark')">极夜黑</button>
      <button class="theme-btn" onclick="setTheme('carbon')">碳纤维</button>
      <button class="theme-btn" onclick="setTheme('blue')">赛道蓝</button>
      <button class="theme-btn" onclick="setTheme('light')">素雅灰</button>
      <button class="theme-btn" onclick="document.getElementById('bg-file-input').click()">上传壁纸</button>
      <input type="file" id="bg-file-input" accept="image/*" style="display:none;" onchange="uploadCustomBg(this)">
    </div>
  </div>

  <div class="card">
    <form action="/" method="get" id="search-form">
      <div class="search-grid">
        <select name="manual" title="筛选车型手册">
          <option value="">全部车型手册</option>
          {% for m in manuals_list %}
            <option value="{{ m.filename }}" {% if selected_manual == m.filename %}selected{% endif %}>{{ m.filename }}</option>
          {% endfor %}
        </select>

        <select name="mode" title="切换检索模式">
          <option value="torque" {% if mode == 'torque' %}selected{% endif %}>🔧 查螺丝尺寸与扭矩</option>
          <option value="exploded" {% if mode == 'exploded' %}selected{% endif %}>💥 搜爆炸图 / 扫描原图</option>
        </select>

        <input type="text" name="q" id="q-input" value="{{ query }}" placeholder="输俗称/尺寸/多词组合（如：鲍鱼、龙头、卡钳 M10、放油螺丝）" autofocus>
        <button type="submit" class="btn-search">立即搜索</button>
      </div>
    </form>

    <div class="quick-bar">
      <span>⚡ 常用部位直达：</span>
      {% for kw in ['鲍鱼', '龙头', '三星', '放油螺丝', '火花塞', '上泵', '小飞', '倒叉', '离合器'] %}
        <a class="quick-chip" href="/?q={{ kw|urlencode }}&manual={{ selected_manual|urlencode }}&mode={{ mode }}">{{ kw }}</a>
      {% endfor %}
    </div>

    <div class="conv-bar">
      <span>📐 <b>扭矩速算：</b></span>
      <input id="conv-nm" type="number" step="any" placeholder="输入 N·m" style="width:110px;padding:5px 8px;" oninput="calcTorque(this.value)">
      <span id="conv-res" style="color:#0369a1;font-weight:700;">= 0.00 kgf·m | 0.00 ft·lb | 0.0 in·lb</span>
    </div>

    {% if query %}
      <div style="margin-top:16px;font-size:14px;color:#475569;">
        {% if mode == 'exploded' %}
          💥 爆炸图/扫描原图检索 "<b>{{ query }}</b>"：共定位到 <b>{{ pdf_pages|length }}</b> 个相关 PDF 原页
        {% else %}
          🔧 螺丝扭矩检索 "<b>{{ query }}</b>"：匹配到 <b>{{ useful_results|length }}</b> 条干货记录
          {% if plain_results %}（另有 {{ plain_results|length }} 条纯名词提及已折叠至底部）{% endif %}
        {% endif %}
        {% if expanded_aliases %}
          <div style="margin-top:5px;font-size:12px;color:#2563eb;">
            💡 已自动联动官方/俗称近义词：{{ expanded_aliases | join(' / ') }}
          </div>
        {% endif %}
      </div>

      {% if mode == 'exploded' %}
        {% if pdf_pages %}
          <div class="exploded-grid">
            {% for p in pdf_pages %}
              <div class="exploded-card" onclick='openSourceModal({{ p.filename|tojson }}, {{ p.page_num }}, "")'>
                <img src="/api/page_image/{{ p.filename|urlencode }}/{{ p.page_num }}" loading="lazy" alt="第{{ p.page_num }}页">
                <div style="padding:10px 12px;font-size:12.5px;">
                  <div style="font-weight:700;color:#0f172a;">📄 {{ p.filename }}</div>
                  <div style="color:#2563eb;font-weight:700;margin-top:3px;">第 {{ p.page_num }} 页 · 点击查看大图与前后页</div>
                  <div style="color:#64748b;font-size:11.5px;margin-top:4px;">{{ p.snippet }}</div>
                </div>
              </div>
            {% endfor %}
          </div>
        {% else %}
          <p style="color:#64748b;text-align:center;padding:24px 0;">未在当前 PDF 扫描手册中找到包含该关键词的页面（可切换为“全部车型手册”或尝试“查螺丝尺寸与扭矩”模式）。</p>
        {% endif %}
      {% else %}
        <div class="torque-grid">
          {% for r in useful_results %}
            <div class="torque-card {% if r.warnings %}has-warn{% endif %}">
              <div class="card-meta-line">
                <span>
                  📄 <b>{{ r.filename }}</b>
                </span>
                <span style="font-size:11.5px;color:#64748b;">点击右侧页码核对原文/原图</span>
              </div>
              <div class="card-body-5">
                <div>
                  <div class="col-label">部件与紧固位置</div>
                  <div class="val-part">{{ r.part_html|safe }}</div>
                </div>
                <div>
                  <div class="col-label">螺丝规格 / 长度 / 数量</div>
                  <div class="val-spec">{{ r.spec_html|safe }}</div>
                  {% if r.mat_html != '-' %}
                    <div style="margin-top:4px;"><span style="font-size:11px;background:#f3e8ff;color:#6b21a8;padding:2px 6px;border-radius:4px;font-weight:700;">材质: {{ r.mat_html|safe }}</span></div>
                  {% endif %}
                </div>
                <div>
                  <div class="col-label">标准扭矩</div>
                  <div class="val-torque">⚙️ {{ r.torque_html|safe }}</div>
                </div>
                <div>
                  <div class="col-label">上胶 / 润滑 / 工艺</div>
                  <div class="val-glue">
                    {% if r.glue_html != '-' %}<b>{{ r.glue_html|safe }}</b>{% endif %}
                    {% if r.note_html != '-' %}<div style="color:#64748b;font-size:12px;margin-top:2px;">{{ r.note_html|safe }}</div>{% endif %}
                    {% if r.glue_html == '-' and r.note_html == '-' %}-{% endif %}
                  </div>
                </div>
                <div>
                  <div class="col-label">手册原文页码</div>
                  <button class="page-link-btn" type="button" onclick='openSourceModal({{ r.filename|tojson }}, {{ r.page_num }}, {{ (r.orig_page_ref or "")|tojson }})'>
                    {% if r.is_pdf %}🖼️ 第 {{ r.page_num }} 页{% elif r.orig_page_ref %}📄 P.{{ r.orig_page_ref }} (第{{ r.page_num }}段){% else %}📄 第 {{ r.page_num }} 页{% endif %}
                  </button>
                </div>
              </div>
              {% for w in r.warnings %}
                <div class="warn-banner">⚠️ {{ w }}</div>
              {% endfor %}
            </div>
          {% endfor %}
        </div>

        {% if plain_results %}
          <details style="margin-top:16px;">
            <summary style="cursor:pointer;color:#64748b;font-size:13px;font-weight:600;">
              📂 查看其他纯文字/目录提及 ({{ plain_results|length }} 条，不含扭矩参数)
            </summary>
            <div class="torque-grid">
              {% for r in plain_results %}
                <div class="torque-card" style="border-left-color:#94a3b8;padding:10px 14px;">
                  <div class="card-meta-line" style="margin-bottom:4px;">
                    <span>📄 {{ r.filename }} (第 {{ r.page_num }} 页)</span>
                    <button class="page-link-btn" type="button" onclick='openSourceModal({{ r.filename|tojson }}, {{ r.page_num }}, "")'>{% if r.is_pdf %}🖼️ 查看第 {{ r.page_num }} 页原图{% else %}📄 查看第 {{ r.page_num }} 页原文{% endif %}</button>
                  </div>
                  <div style="font-size:13px;color:#475569;">{{ r.formatted_text|safe }}</div>
                </div>
              {% endfor %}
            </div>
          </details>
        {% endif %}
      {% endif %}
    {% endif %}
  </div>

  <!-- 手册上传与管理 -->
  <div class="card">
    <h3 style="margin-top:0;">📤 上传新维修手册 & 在库管理</h3>
    <form action="/upload" method="post" enctype="multipart/form-data" style="display:flex;gap:10px;flex-wrap:wrap;align-items:center;">
      <input type="file" name="doc_file" accept=".pdf,.docx,.doc" required>
      {% if admin_required %}
        <input type="password" name="admin_key" placeholder="管理口令" style="width:160px;padding:7px 10px;" required>
      {% endif %}
      <button type="submit" class="btn-search" style="width:auto;padding:8px 18px;font-size:13px;">上传并自动解析入库</button>
    </form>

    <table class="manage-table">
      <thead>
        <tr>
          <th>文档文件名</th>
          <th>状态</th>
          <th>解析进度</th>
          <th>入库时间</th>
          <th>操作</th>
        </tr>
      </thead>
      <tbody id="manual-list">
        <tr><td colspan="5" style="text-align:center;color:#888;">正在加载...</td></tr>
      </tbody>
    </table>
  </div>

  <!-- 扫描原图与原文核对弹窗 -->
  <div id="page-modal" class="modal-bg" onclick="if(event.target===this) closePageModal()">
    <div class="modal-box">
      <div class="modal-hd">
        <div id="modal-title" style="font-weight:700;font-size:14px;">手册原文核对</div>
        <div style="display:flex;gap:8px;align-items:center;">
          <button class="theme-btn" onclick="stepPage(-1)">⬅ 上一页</button>
          <button class="theme-btn" onclick="stepPage(1)">下一页 ➡</button>
          <button class="btn-danger" onclick="closePageModal()">关闭</button>
        </div>
      </div>
      <div class="modal-bd" style="text-align:left;">
        <div id="modal-img-wrap" style="text-align:center;margin-bottom:12px;display:none;">
          <img id="modal-img" src="" alt="原图加载中...">
        </div>
        <div id="modal-raw-wrap" style="background:#fff;border:1px solid #cbd5e1;border-radius:8px;padding:14px;font-family:monospace;font-size:13px;line-height:1.65;white-space:pre-wrap;color:#1e293b;"></div>
      </div>
    </div>
  </div>

  <script>
    const THEMES = {
      dark: "radial-gradient(circle at top, #2c3e50, #0a0a0a)",
      carbon: "repeating-linear-gradient(45deg, #181818 0px, #181818 10px, #101010 10px, #101010 20px)",
      blue: "linear-gradient(135deg, #0f2027 0%, #203a43 50%, #2c5364 100%)",
      light: "linear-gradient(120deg, #fdfbfb 0%, #ebedee 100%)"
    };
    function setTheme(k) {
      if (THEMES[k]) {
        document.body.style.backgroundImage = THEMES[k];
        localStorage.setItem('manual_theme_bg', THEMES[k]);
      }
    }
    const savedBg = localStorage.getItem('manual_theme_bg');
    if (savedBg) document.body.style.backgroundImage = savedBg;
    else setTheme('dark');

    function uploadCustomBg(input) {
      if (!input.files || !input.files[0]) return;
      const fd = new FormData();
      fd.append('bg_file', input.files[0]);
      fetch('/upload_bg', { method: 'POST', body: fd }).then(r => r.json()).then(res => {
        if (res.success) {
          const s = `url('${res.url}')`;
          document.body.style.backgroundImage = s;
          localStorage.setItem('manual_theme_bg', s);
        }
      });
    }

    function calcTorque(v) {
      const nm = parseFloat(v);
      const out = document.getElementById('conv-res');
      if (isNaN(nm)) { out.textContent = '= 0.00 kgf·m | 0.00 ft·lb | 0.0 in·lb'; return; }
      out.textContent = `= ${(nm * 0.10197).toFixed(2)} kgf·m | ${(nm * 0.73756).toFixed(2)} ft·lb | ${(nm * 8.8507).toFixed(1)} in·lb`;
    }

    let modalFile = '', modalPage = 1, modalOrigRef = '';
    function openSourceModal(fn, page, origRef) {
      modalFile = fn;
      modalPage = page;
      modalOrigRef = origRef || '';
      refreshModalContent();
      document.getElementById('page-modal').style.display = 'flex';
    }
    function stepPage(delta) {
      if (modalPage + delta < 1) return;
      modalPage += delta;
      modalOrigRef = '';
      refreshModalContent();
    }
    function refreshModalContent() {
      const refHint = modalOrigRef ? ` · 原手册 P.${modalOrigRef}` : '';
      document.getElementById('modal-title').textContent = `📄 ${modalFile} · 第 ${modalPage} 页/段${refHint}`;
      const imgWrap = document.getElementById('modal-img-wrap');
      const imgEl = document.getElementById('modal-img');
      const rawWrap = document.getElementById('modal-raw-wrap');
      rawWrap.textContent = '正在读取该页完整原文...';
      imgWrap.style.display = 'none';

      fetch(`/api/page_source?filename=${encodeURIComponent(modalFile)}&page=${modalPage}`)
        .then(r => r.json())
        .then(res => {
          if (!res.success) {
            rawWrap.textContent = res.msg || '未找到该页内容';
            return;
          }
          if (res.is_pdf && res.image_url) {
            imgEl.src = res.image_url;
            imgWrap.style.display = 'block';
          }
          rawWrap.textContent = res.raw_text || '(该页无识别文本)';
        })
        .catch(() => { rawWrap.textContent = '读取原文接口失败'; });
    }
    function closePageModal() { document.getElementById('page-modal').style.display = 'none'; }

    function deleteManual(id, filename) {
      if (!confirm(`⚠️ 确定彻底删除【${filename}】及其索引吗？`)) return;
      const fd = new FormData();
      {% if admin_required %}
        const k = prompt('请输入管理口令确认删除：');
        if (!k) return;
        fd.append('admin_key', k);
      {% endif %}
      fetch('/delete/' + id, { method: 'POST', body: fd }).then(r => r.json()).then(res => {
        if (res.success) updateStatus();
        else alert(res.msg || '删除失败');
      });
    }

    function updateStatus() {
      fetch('/api/status').then(r => r.json()).then(rows => {
        const tbody = document.getElementById('manual-list');
        if (!rows.length) {
          tbody.innerHTML = '<tr><td colspan="5" style="text-align:center;color:#888;">暂无入库手册</td></tr>';
          return;
        }
        tbody.innerHTML = rows.map(r => {
          const pct = r.total_pages > 0 ? Math.round(r.current_page / r.total_pages * 100) : 0;
          const stClass = r.status === 'completed' ? 'status-completed' : 'status-processing';
          return `<tr>
            <td><b>${r.filename}</b></td>
            <td><span class="status-tag ${stClass}">${r.status}</span></td>
            <td><div class="progress-box"><div class="progress-bar" style="width:${pct}%">${r.current_page}/${r.total_pages}</div></div></td>
            <td>${r.processed_at || ''}</td>
            <td><button class="btn-danger" onclick='deleteManual(${r.id}, ${JSON.stringify(r.filename)})'>删除</button></td>
          </tr>`;
        }).join('');
      });
    }
    updateStatus();
  </script>
</body>
</html>"""


@app.route("/", methods=["GET"])
def index():
    query = request.args.get("q", "").strip()
    selected_manual = request.args.get("manual", "").strip()
    mode = request.args.get("mode", "torque").strip()
    if mode not in ("torque", "exploded"):
        mode = "torque"

    manuals_list = get_active_manuals()
    useful_results = []
    plain_results = []
    pdf_pages = []
    expanded_aliases = []

    if query and os.path.exists(DB_PATH):
        token_groups, all_terms = expand_query_tokens(query)
        expanded_aliases = [t for t in all_terms if t.lower() not in [x.lower() for x in re.split(r"\s+", query)]]

        try:
            conn = sqlite3.connect(DB_PATH)
            cursor = conn.cursor()

            group_sqls = []
            params = []
            for grp in token_groups:
                or_parts = []
                for term in grp:
                    or_parts.append("(p.raw_text LIKE ? OR p.mapped_terms LIKE ?)")
                    lv = f"%{term}%"
                    params.extend([lv, lv])
                group_sqls.append("(" + " OR ".join(or_parts) + ")")

            where_sql = " AND ".join(group_sqls)
            if selected_manual:
                where_sql = f"p.filename = ? AND ({where_sql})"
                params = [selected_manual] + params

            if mode == "exploded":
                where_sql = f"LOWER(p.filename) LIKE '%.pdf' AND ({where_sql})"

            sql = f"""
                SELECT p.filename, p.page_number, p.raw_text, COALESCE(m.total_pages, 0)
                FROM page_contents p
                INNER JOIN manuals m ON p.filename = m.filename
                WHERE {where_sql}
                LIMIT 80
            """
            rows = cursor.execute(sql, params).fetchall()
            conn.close()

            if mode == "exploded":
                seen_pages = set()
                for fn, pnum, raw_text, tot in rows:
                    if (fn, pnum) in seen_pages:
                        continue
                    seen_pages.add((fn, pnum))
                    if find_pdf_path(fn):
                        snippet = re.sub(r"\s+", " ", raw_text).strip()[:90]
                        pdf_pages.append({
                            "filename": fn,
                            "page_num": pnum,
                            "total_pages": tot,
                            "snippet": snippet,
                        })
            else:
                for fn, pnum, raw_text, _tot in rows:
                    u_items, p_items = parse_result_item(fn, pnum, raw_text, query, expanded_terms=all_terms)
                    useful_results.extend(u_items)
                    plain_results.extend(p_items)
                useful_results.sort(key=lambda x: (-x["score"], 1 if x["warnings"] else 0))
        except Exception as e:
            print(f"[!] 检索异常: {e}")

    return render_template_string(
        HTML_TEMPLATE,
        query=query,
        selected_manual=selected_manual,
        mode=mode,
        manuals_list=manuals_list,
        useful_results=useful_results,
        plain_results=plain_results,
        pdf_pages=pdf_pages,
        expanded_aliases=expanded_aliases,
        admin_required=bool(ADMIN_KEY),
    )


@app.route("/backgrounds/<path:filename>")
def get_bg_image(filename):
    return send_from_directory(BG_DIR, filename)


@app.route("/upload_bg", methods=["POST"])
def upload_bg():
    if "bg_file" not in request.files:
        return jsonify({"success": False, "msg": "No file uploaded"})
    file = request.files["bg_file"]
    if file.filename == "":
        return jsonify({"success": False, "msg": "Empty filename"})
    try:
        for old in glob.glob(os.path.join(BG_DIR, "custom_bg_*")):
            try:
                os.remove(old)
            except Exception:
                pass
    except Exception:
        pass
    ext = os.path.splitext(file.filename)[1]
    filename = "custom_bg_current" + ext
    save_path = os.path.join(BG_DIR, filename)
    file.save(save_path)
    return jsonify({"success": True, "url": f"/backgrounds/{filename}?v={os.path.getmtime(save_path)}"})


@app.route("/api/status", methods=["GET"])
def get_status():
    data = []
    if os.path.exists(DB_PATH):
        try:
            conn = sqlite3.connect(DB_PATH)
            rows = conn.execute(
                "SELECT id, filename, COALESCE(total_pages, 0), COALESCE(current_page, 0), COALESCE(status, 'completed'), processed_at FROM manuals ORDER BY id DESC"
            ).fetchall()
            for r in rows:
                data.append({
                    "id": r[0],
                    "filename": r[1],
                    "total_pages": r[2],
                    "current_page": r[3],
                    "status": r[4],
                    "processed_at": r[5],
                })
            conn.close()
        except Exception as e:
            print(f"[!] 状态查询异常: {e}")
    return jsonify(data)


@app.route("/upload", methods=["POST"])
def upload_file():
    if ADMIN_KEY and request.form.get("admin_key", "").strip() != ADMIN_KEY:
        return "管理口令不正确，拒绝上传", 403
    try:
        if "doc_file" in request.files:
            file = request.files["doc_file"]
            valid_exts = (".pdf", ".docx", ".doc")
            if file and file.filename.lower().endswith(valid_exts):
                save_path = os.path.join(RAW_DIR, file.filename)
                file.save(save_path)
                conn = sqlite3.connect(DB_PATH)
                conn.execute(
                    """
                    INSERT INTO manuals (filename, total_pages, current_page, status)
                    VALUES (?, 0, 0, 'processing')
                    ON CONFLICT(filename) DO UPDATE SET status='processing', current_page=0
                    """,
                    (file.filename,),
                )
                conn.commit()
                conn.close()
                python_exec = os.path.join(BASE_DIR, "venv", "bin", "python3")
                if not os.path.exists(python_exec):
                    python_exec = "python3"
                subprocess.Popen([python_exec, SCANNER_SCRIPT])
    except Exception as e:
        print(f"[!] 上传保存失败: {e}")
    return redirect(url_for("index"))


@app.route("/delete/<int:manual_id>", methods=["POST"])
def delete_manual(manual_id):
    if ADMIN_KEY and request.form.get("admin_key", "").strip() != ADMIN_KEY:
        return jsonify({"success": False, "msg": "管理口令不正确，拒绝删除"}), 403
    if os.path.exists(DB_PATH):
        try:
            conn = sqlite3.connect(DB_PATH)
            row = conn.execute("SELECT filename FROM manuals WHERE id = ?", (manual_id,)).fetchone()
            if row:
                filename = row[0]
                conn.execute("DELETE FROM manuals WHERE id = ?", (manual_id,))
                conn.execute("DELETE FROM page_contents WHERE filename = ?", (filename,))
                conn.commit()
                for d in [RAW_DIR, PROCESSED_DIR]:
                    p = os.path.join(d, filename)
                    if os.path.exists(p):
                        os.remove(p)
                for p in glob.glob(os.path.join(PAGE_CACHE_DIR, f"{filename}_p*.jpg")):
                    try:
                        os.remove(p)
                    except OSError:
                        pass
            conn.close()
            return jsonify({"success": True})
        except Exception as e:
            return jsonify({"success": False, "msg": str(e)})
    return jsonify({"success": False, "msg": "Database not found"})


if __name__ == "__main__":
    app.run(host="0.0.0.0", port=8888, debug=False)
