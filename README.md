# Moto Manual Search · 机车维修手册 & 扭矩/爆炸图智能速查系统

一款专为摩托车维修与改装设计的**本地/轻量服务器版手册检索工具**（不含任何受版权保护的原厂手册文件，需自行上传 PDF/Word 手册解析入库）。

---

## 核心特性

1. **79 组机车圈俗称 ↔ 官方中英文联动检索**
   - 内置 `terms_map.json`，直接搜索 **鲍鱼、蟹脚、钛尺、鸟嘴、鱼眼、三星台、龙头、上泵、小飞、大飞、快排、倒叉、放油螺丝** 等一线常见说法，自动联动手册里的官方词并高亮命中结果。
2. **修车干货置顶 & 5 要素结构化拆解**
   - 自动识别 **部件名称**、**螺丝规格/长度/数量**（附带材质小标签如铜/铝垫片、钛合金）、**标准扭矩**、**上胶/润滑工艺**（乐泰/LOCK 螺纹胶、油脂、角度法），并把无参数的纯名词段落自动折叠到底部，首屏只看干货。
3. **机翻 / OCR 离谱错误物理防呆**
   - 对常见螺栓尺寸（`M4`~`M12`）与扭矩区间做常识防呆校验，自动提示 `in·lb` 误标、OCR 粘连错位（如 `M141.5`）或扫描错字。
4. **独立「💥 爆炸图 / 扫描原图」模式 + 点击页码核对原文**
   - 点击任意一条结果的页码按钮即可弹窗查看**完整原文**（Word 直接展示原文表格段，PDF 自动渲染为 1600px 轻压缩扫描原图并支持上一页/下一页连续翻看）。
5. **按车型筛选 + 空格多词组合 + 扭矩换算**
   - 支持切换车型手册、组合查询（如 `卡钳 M10`），附带常用部位一指快捷按钮与 `N·m ↔ kgf·m ↔ ft·lb ↔ in·lb` 实时速算条。

---

## 运行方式（GitHub 放源码，需本机或云主机运行 Python）

> **说明**：因为本工具需要执行 Python + PyMuPDF + Tesseract OCR 解析你上传的 PDF 手册，所以**不能像纯静态网页那样直接用 GitHub Pages 运行**。别人拿到本仓库后，只需在自己电脑或任意一台云主机/免费容器（如本地 Windows/Mac、Hugging Face Spaces、Render、或自己的 VPS）启动即可：

```bash
git clone https://github.com/DongAier/moto-manual-search.git
cd moto-manual-search
python3 -m venv .venv
source .venv/bin/activate   # Windows: .venv\Scripts\activate
pip install -r requirements.txt
# 若需扫描纯图片 PDF，请确保系统已安装 tesseract-ocr (含 chi_sim 语言包)
python app.py
```

启动后浏览器打开 `http://127.0.0.1:8888`，上传自己的 `.pdf` 或 `.docx` 维修手册即可自动解析入库。
（可选：设置环境变量 `MANUAL_ADMIN_KEY=你的口令` 可为上传和删除按钮加锁防止误删。）
