# -*- coding: utf-8 -*-
"""
AI 研究缺口挖掘助手 · MVP v1.1
运行：pip install flask pypdf  &&  python app.py  → 浏览器打开 http://127.0.0.1:5000

v1.1 相对 v1.0 的改动（对应真实文献测试中发现的问题，见 06-MVP/开发计划与测试记录.md）：
1. PDF 抽出的正文中，中文字符之间常夹空格、句中断行，导致切句切出标题片段
   → 增加文本归一化（合并 CJK 间空格、去掉句中折行）后再切句
2. 标题、表图编号、方法叙述句被误判为缺口
   → 增加黑名单过滤（基准回归/控制变量/稳健性检验/「一、」「表1」等）
3. 「进一步分析」被当作未来研究信号
   → 收紧信号词，只保留「未来研究/后续研究/有待进一步」等明确指向空白的表述
4. 证据集中在同一篇文献
   → 证据按文献轮转取样，保证一条选题的证据来自不同论文
"""
import io
import os
import re
import datetime

from flask import Flask, request, jsonify, render_template, Response

BASE = os.path.dirname(os.path.abspath(__file__))

app = Flask(__name__, template_folder=os.path.join(BASE, "templates"))
app.config["MAX_CONTENT_LENGTH"] = 200 * 1024 * 1024

STATE = {"docs": [], "gaps": [], "topics": [], "ts": None}

CJK = r"\u4e00-\u9fff"


# ---------------------------------------------------------------- 文本处理

def _norm(text):
    """合并中文字符之间的空格、去掉句中硬换行，修复 PDF 抽取的排版噪声。"""
    t = (text or "").replace("\u3000", " ")
    t = re.sub(rf"(?<=[{CJK}])\s+(?=[{CJK}])", "", t)
    t = re.sub(rf"(?<=[{CJK}])\s+(?=[，。；：、！？（）“”《》])", "", t)
    t = re.sub(rf"(?<=[，。；：、！？（）“”《》])\s+(?=[{CJK}])", "", t)
    t = re.sub(r"(?<=[0-9])\s+(?=[%．。])", "", t)
    t = re.sub(r"[ \t]{2,}", " ", t)
    return t.strip()


def _clean_page(text):
    """按页处理：先归一化，再把段内换行接起来（PDF 里的换行多为排版折行，不是段落）。"""
    t = _norm(text)
    lines = [l.strip() for l in t.split("\n") if l.strip()]
    return "".join(lines) if lines else ""


BLACKLIST = ["基准回归", "控制变量", "稳健性检验", "描述性统计", "样本区间", "列（", "列(",
             "表1", "表2", "表3", "表4", "图1", "图2", "图3", "图4", "参考文献", "作者简介",
             "基金项目", "通讯作者", "收稿日期", "关键词", "中图分类号", "文献标识码",
             "Heckman", "IV估计", "固定效应模型", "面板数据模型"]

HEADING_RE = re.compile(r"^[\s（(]*([一二三四五六七八九十]+[、.．]|[0-9]+[、.．]|[0-9]+\.[0-9])")

GAP_WORDS = ["不足", "缺乏", "尚未", "局限", "空白", "忽略", "忽视", "未能", "难以", "无法",
             "仍需", "偏少", "鲜有", "有待", "欠缺", "不充分", "未涉及", "较少涉及"]
FUTURE_WORDS = ["未来研究", "后续研究", "进一步研究", "有待进一步", "尚待", "值得进一步",
                "可作为未来", "未来可", "有待深化", "有待拓展"]
STRONG_GAP = ["局限", "不足", "尚未", "缺乏", "忽视", "忽略", "未能", "空白", "欠缺", "鲜有"]
# 缺口表述的研究主体词：缺的是「研究」，不是物件
SUBJECT_WORDS = ["现有研究", "已有研究", "以往研究", "既有研究", "相关研究", "传统研究",
                 "现有文献", "已有文献", "现有成果", "学者", "这类文献", "这些研究",
                 "研究大多", "研究主要", "研究往往", "研究普遍", "未来研究", "后续研究"]

CATEGORIES = {
    "theory": {
        "name": "理论缺口",
        "desc": "既有理论框架未覆盖新情境/新变量，机制解释力不足",
        "words": ["理论框架", "理论解释", "理论视角", "解释框架", "分析框架", "理论模型",
                  "理论机制", "范式", "构念", "命题", "理论逻辑", "理论边界",
                  "theor", "framework", "mechanis", "hypothes", "paradigm", "construct"],
    },
    "method": {
        "name": "方法缺口",
        "desc": "研究设计存在局限，因果识别与动态过程难以刻画",
        "words": ["横截面", "截面数据", "研究设计", "因果推断", "因果识别", "识别策略",
                  "内生性", "工具变量", "双重差分", "倾向得分", "稳健性", "估计方法",
                  "测量误差", "实验设计", "样本选择", "纵向", "追踪", "面板数据",
                  "method", "cross-sectional", "longitudinal", "causal", "robustness",
                  "endogeneity", "identification"],
    },
    "scene": {
        "name": "场景缺口",
        "desc": "研究对象的场景/情境覆盖不足，结论可迁移性待验证",
        "words": ["场景", "情境", "行业", "地区", "区域", "城市", "农村", "制造业", "服务业",
                  "外部效度", "可迁移", "跨文化", "企业异质性", "异质性",
                  "context", "industry", "region", "setting", "external validity", "transferab"],
    },
    "data": {
        "name": "数据缺口",
        "desc": "数据粒度与指标覆盖不足，机制过程存在黑箱",
        "words": ["数据", "指标", "数据库", "样本量", "样本信息", "过程数据", "细粒度",
                  "微观数据", "招聘平台", "问卷调查", "人口普查", "缺失值",
                  "data", "indicator", "dataset", "missing", "measurement error",
                  "process data", "granular", "survey"],
    },
}

# 类别判定的优先级：数据 > 方法 > 场景 > 理论（越具体越优先）
PRIORITY = ["data", "method", "scene"]


def extract_pdf(data, filename):
    from pypdf import PdfReader

    reader = PdfReader(io.BytesIO(data))
    pages = []
    for pg in reader.pages:
        try:
            pages.append(_clean_page(pg.extract_text() or ""))
        except Exception:
            pages.append("")
    body = "\n".join(pages)
    if len(re.findall(rf"[{CJK}]", body)) + len(re.findall(r"[A-Za-z]", body)) < 300:
        raise ValueError("可提取文本过少，可能是扫描版或加密 PDF")

    head_raw = reader.pages[0].extract_text() or ""
    title = _guess_title(head_raw, filename)
    year = _guess_year(reader, head_raw, filename)
    return {"title": title, "year": year, "pages": len(pages), "body": body, "page_texts": pages}


TITLE_BAD = ["摘要", "关键词", "Abstract", "ABSTRACT", "作者简介", "基金项目", "DOI",
             "中图分类号", "文献标识码", "收稿日期", "第", "期", "Journal", "Vol"]


def _guess_title(head_raw, filename):
    """题名以文件名为准（N16_xxx_2026 -> xxx），文件名不规范时才从首页兜底。
    实测 PDF 首页首行常混入作者单位、栏目名，按行取最长反而更错。"""
    stem = filename.rsplit(".", 1)[0]
    stem = re.sub(r"^[A-Za-z]+\d+[_\-\s]*", "", stem)        # 去掉 N16_ / A3_ / W10_ 这类编号
    stem = re.sub(r"[_\-\s]*(20[0-2][0-9])$", "", stem)        # 去掉结尾年份
    stem = stem.replace("_", " ").strip()
    if len(stem) >= 6:
        return stem[:90]
    lines = [l.strip(" 　*") for l in _norm(head_raw).split("\n")]
    lines = [l for l in lines if 6 <= len(l) <= 60 and not any(b in l for b in TITLE_BAD)]
    return (max(lines, key=len) if lines else "未命名文献")[:90]


def _guess_year(reader, head_raw, filename):
    """年份优先级：文件名 _YYYY → PDF 元数据 → 首页 2010-2026 区间字符串。"""
    m = re.search(r"_(20[0-2][0-9])\.pdf$", filename)
    if m:
        return m.group(1)
    try:
        meta = reader.metadata or {}
        raw = str(meta.get("/CreationDate", ""))
        m = re.search(r"(20[0-2][0-9])", raw)
        if m:
            return m.group(1)
    except Exception:
        pass
    for m in re.finditer(r"(20[1-2][0-9])", head_raw[:400]):
        return m.group(1)
    return "年份未识别"


# 缺口句必须指向「研究」本身，而不是物件或能力
GAP_PATTERNS = [
    # 现有/以往研究做得不够
    r"(现有|已有|以往|既有|当前|相关|传统|先前|这类|上述)(研究|文献|成果|分析|工作|做法|实证)[^。]{0,45}(不足|缺乏|尚未|局限|空白|忽略|忽视|未能|欠缺|较少|偏少|未涉及|有待)",
    # 句内反向表述：不足……研究
    r"(不足|缺乏|尚未|局限|空白|忽略|忽视|未能|欠缺|较少|偏少)[^。]{0,25}(研究|文献|分析|考察|探讨)",
    # 数据可得性缺口
    r"(数据|指标|数据库|样本)[^。]{0,20}(缺乏|缺失|不足|未覆盖|难以获取|无法获取|尚未覆盖|无法直接获取)",
    # 明确指向未来研究
    r"(未来研究|后续研究|进一步研究|有待进一步|尚待|值得进一步|未来可)",
]
GAP_PAT = [re.compile(x) for x in GAP_PATTERNS]
# 技术性叙述 / 自我夸赞 / 建模假设，都不是研究缺口
NOISE = ["反向因果", "因果识别策略", "稳健性检验", "内生性问题", "工具变量", "双重差分",
         "突破传统", "突破人类", "能力局限", "技术局限", "硬件局限", "边际贡献",
         "本文的贡献", "缓解", "更加完整", "这里忽略", "本文忽略", "暂不考虑",
         "弥补", "填补", "有效弥补", "本文只包含", "本文选取", "本文采用", "本文使用"]


def sentences_of(doc):
    out = []
    for idx, ptxt in enumerate(doc["page_texts"], start=1):
        for raw in re.split(r"[。！？!?]", ptxt):
            s = raw.strip(" 　、；")
            if not (20 <= len(s) <= 300):
                continue
            if len(re.findall(rf"[{CJK}]", s)) + len(re.findall(r"[A-Za-z]", s)) < 12:
                continue
            if HEADING_RE.match(s):
                continue
            if any(w in s for w in BLACKLIST):
                continue
            if s.count("，") == 0 and len(s) < 30:
                continue
            if len(re.findall(r"[0-9]", s)) > 8 and len(re.findall(rf"[{CJK}]", s)) < 40:
                continue
            if re.match(r"^[\s（(]*(表|图)\s*[0-9]", s):
                continue
            if re.search(r"[=∫∑√]|[A-Za-z]+\s*\(", s) or re.search(r"\b[Tt]\)", s):
                continue
            out.append({"doc": doc["title"], "year": doc["year"], "page": idx, "text": s})
    return out


def score_category(text, key):
    return sum(1 for w in CATEGORIES[key]["words"] if w in text)


def classify(text):
    """按「空白词前后 15 字内出现哪个类别词」来归类，而不是全篇词频。
    返回 theory / method / scene / data。"""
    marks = []
    for w in GAP_WORDS + FUTURE_WORDS:
        start = 0
        while True:
            i = text.find(w, start)
            if i < 0:
                break
            marks.append(i)
            start = i + 1
    for key in PRIORITY:
        for w in CATEGORIES[key]["words"]:
            i = text.find(w)
            while i >= 0:
                if any(abs(mk - i) <= 15 for mk in marks):
                    return key
                i = text.find(w, i + 1)
    return "theory"


def is_gap_sentence(text):
    """严格判据：缺口表述必须指向研究本身。用于判定缺口。"""
    if any(w in text for w in NOISE):
        return False
    if not (any(w in text for w in GAP_WORDS) or any(w in text for w in FUTURE_WORDS)):
        return False
    return any(pat.search(text) for pat in GAP_PAT)


def is_gap_loose(text):
    """宽松判据：句中同时出现空白词与研究主体词/领域词，用于兜底取证据。"""
    if any(w in text for w in NOISE):
        return False
    has_gap = any(w in text for w in GAP_WORDS) or any(w in text for w in FUTURE_WORDS)
    has_subject = any(w in text for w in SUBJECT_WORDS) or any(w in text for w in ["研究", "文献", "数据", "分析"])
    return has_gap and has_subject


def build_gaps_and_topics(docs):
    sents = []
    for d in docs:
        sents.extend(sentences_of(d))

    gaps, topics = [], []

    def best_key(s):
        return classify(s["text"])

    for key, cfg in CATEGORIES.items():
        pool = [s for s in sents if is_gap_sentence(s["text"]) and classify(s["text"]) == key]
        if not pool:
            continue

        # 代表表述必须同时满足：有研究主体词 + 有强缺口词；否则该类不出缺口
        strong = [s for s in pool
                  if any(w in s["text"] for w in STRONG_GAP)
                  and any(w in s["text"] for w in SUBJECT_WORDS)]
        if not strong:
            continue
        rep = min(strong, key=lambda s: abs(len(s["text"]) - 45))
        gaps.append({
            "type": key,
            "name": cfg["name"],
            "desc": cfg["desc"],
            "statement": rep["text"],
            "loc": f"{rep['doc']}（{rep['year']}）第 {rep['page']} 页",
            "doc_count": len(sorted({s["doc"] for s in pool})),
            "docs": sorted({s["doc"] for s in pool}),
            "count": len(pool),
        })

    names = {
        "theory": "既有理论在新情境下的适用边界与机制拓展研究",
        "method": "从横截面到纵向：关键变量的动态效应与因果识别研究",
        "scene": "新兴场景下既有结论的适用性与可迁移性检验研究",
        "data": "基于细粒度过程数据的机制路径检验研究",
    }
    used = set()
    for g in gaps:
        strict = [s for s in sents
                  if is_gap_sentence(s["text"])
                  and classify(s["text"]) == g["type"]
                  and s["text"] not in used]
        loose = [s for s in sents
                 if is_gap_loose(s["text"])
                 and classify(s["text"]) == g["type"]
                 and s["text"] not in used]
        pool = strict  # 只用严格缺口句作证据；loose 仅保留接口，不参与取证据
        # 证据按文献轮转取样，保证一条选题的证据来自不同论文
        by_doc = {}
        for s in sorted(pool, key=lambda x: -len(x["text"])):
            by_doc.setdefault(s["doc"], []).append(s)
        picked = []
        while len(picked) < 3 and any(by_doc.values()):
            for k in list(by_doc.keys()):
                if by_doc[k]:
                    picked.append(by_doc[k].pop(0))
                if len(picked) >= 3:
                    break
        if len(picked) < 2:
            continue
        used.update(e["text"] for e in picked)
        parts = [x.strip() for x in re.split(r"[，。；、,]", g["statement"]) if x.strip()]
        angle = ""
        for x in parts:
            x = re.sub(r"^(然而|当然|但|此外|因此|由于|同时|另外|值得注意的是|事实上|总体上|一种策略是)", "", x).strip()
            if len(x) >= 8:
                angle = x[:26]
                break
        topics.append({
            "title": names[g["type"]],
            "angle": angle,
            "desc": g["desc"],
            "gap": g["name"],
            "evidence": [{"doc": s["doc"], "year": s["year"], "page": s["page"], "text": s["text"]} for s in picked],
        })
    return gaps, topics[:5]


def enhance_with_llm(docs, gaps):
    """预留接口：接入大模型后用于润色缺口表述；引句仍从原文截取，模型不得生成证据。"""
    return gaps


# ---------------------------------------------------------------- 路由

@app.get("/")
def index():
    return render_template("index.html")


@app.post("/upload")
def upload():
    files = request.files.getlist("files")
    if not files:
        return jsonify({"ok": False, "msg": "没有收到文件"}), 400

    STATE["docs"] = []
    ok, failed = [], []
    for f in files:
        name = f.filename or "未命名.pdf"
        if not name.lower().endswith(".pdf"):
            failed.append({"name": name, "reason": "仅支持 PDF 格式"})
            continue
        try:
            doc = extract_pdf(f.read(), name)
            doc["file"] = name
            STATE["docs"].append(doc)
            ok.append({"name": name, "title": doc["title"], "pages": doc["pages"]})
        except Exception as e:
            failed.append({"name": name, "reason": str(e) or "解析失败"})

    STATE["gaps"], STATE["topics"] = [], []
    return jsonify({"ok": True, "files": ok, "failed": failed, "count": len(STATE["docs"])})


@app.post("/analyze")
def analyze():
    if not STATE["docs"]:
        return jsonify({"ok": False, "msg": "请先上传文献"}), 400
    gaps, topics = build_gaps_and_topics(STATE["docs"])
    STATE["gaps"], STATE["topics"] = gaps, topics
    STATE["ts"] = datetime.datetime.now().strftime("%Y-%m-%d %H:%M")
    if not gaps:
        return jsonify({"ok": False, "msg": "未在文献中检索到明确的缺口表述，建议补充文献"})
    return jsonify({
        "ok": True,
        "gaps": gaps,
        "topics": topics,
        "docs": [{"title": d["title"], "year": d["year"], "pages": d["pages"]} for d in STATE["docs"]],
    })


@app.get("/export")
def export():
    if not STATE["gaps"]:
        return Response("请先完成分析", mimetype="text/plain; charset=utf-8")
    lines = ["# 研究缺口分析报告", "", f"- 生成时间：{STATE['ts']}", f"- 文献数：{len(STATE['docs'])}", "", "## 一、研究缺口", ""]
    for i, g in enumerate(STATE["gaps"], 1):
        lines += [f"### {i}. [{g['name']}] {g['statement'][:40]}", "",
                  f"- 类型判断：{g['desc']}", f"- 代表性表述：{g['statement']}",
                  f"- 出处：{g['loc']}", f"- 支撑文献：{g['doc_count']} 篇（命中 {g['count']} 处）", ""]
    lines += ["## 二、选题推荐", ""]
    for i, t in enumerate(STATE["topics"], 1):
        lines += [f"### 选题 {i}：{t['title']}", "", f"- 对应缺口：{t['gap']}",
                  f"- 切入角度：{t['angle']}", "", "**原文证据**", ""]
        for ev in t["evidence"]:
            lines += [f"> “{ev['text']}”", f"> ——《{ev['doc']}》（{ev['year']}），第 {ev['page']} 页", ""]
    return Response("\n".join(lines), mimetype="text/markdown; charset=utf-8",
                    headers={"Content-Disposition": "attachment; filename=research_gap_report.md"})


@app.post("/reset")
def reset():
    STATE.update({"docs": [], "gaps": [], "topics": [], "ts": None})
    return jsonify({"ok": True})


if __name__ == "__main__":
    print("AI 研究缺口挖掘助手 MVP → http://127.0.0.1:5000")
    app.run(host="127.0.0.1", port=5000, debug=False)
