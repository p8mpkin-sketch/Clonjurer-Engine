"""
V4 AI 视觉闭环纠错引擎。

定位(门控兜底, 不是第一响应):
  确定性管线(iframe 递归 / 活体回补 / 渲染修复循环)完成后, 诚实评分仍低于
  AI_REPAIR_TRIGGER_SCORE 时, 才把【原站截图 + 克隆截图 + HTML 结构摘要】
  交给多模态大模型(OpenAI 兼容接口, 如 DeepSeek-V4.1 视觉版):
    a) 对比视觉差异, 定位缺失背景/错位表单/空白区域;
    b) 输出【AI 样式补丁 JSON】: css + html_insert[];
  系统自动持久化补丁到 static/css/ai_patch.css 并在 index.html 注入引用,
  随后离线重渲染 + 重新三通道评分, 迭代至达标或轮数用尽。

补丁格式(模型输出):
  {
    "diagnosis": "差异分析(中文)",
    "css": "追加的 CSS 代码",
    "html_insert": [{"selector": "body", "position": "beforeend", "html": "..."}],
    "notes": "补充说明"
  }
"""
import base64
import json
import re
import tempfile
from contextlib import suppress
from typing import Any
from pathlib import Path

import requests
from PIL import Image

import config
from core import llm_usage

AI_PATCH_LINK = '<link id="ai-vision-patch" rel="stylesheet" href="/static/css/ai_patch.css">'
AI_HTML_MARKER = "<!--ai-vision-html-->"

_SYSTEM_PROMPT = (
    "你是网页视觉还原专家。用户提供同一页面的原站截图(标准答案)与本地克隆截图(存在缺陷), "
    "以及引擎实测的差异区域、两侧版面块坐标对照和差异处克隆页元素的选择器与计算样式。"
    "请输出 CSS 补丁让克隆页在视觉上逼近原站。只输出一个 JSON 对象, 不要 markdown 代码块, 不要解释。格式:\n"
    '{"diagnosis": "中文差异分析", "css": "追加的CSS代码(可为空字符串)", '
    '"html_insert": [{"selector": "body", "position": "beforeend", "html": "插入的HTML片段"}], '
    '"notes": "补充说明"}\n'
    "硬性要求:\n"
    "1. 选择器只用用户给出的选择器(版面块对照/差异元素里列出的), 不要臆造类名; 规则加 !important。\n"
    "2. 优先修尺寸、间距、显示/隐藏、换行、字号行高、背景色这类「克隆里元素在、但样式不对」的偏差; "
    "版面块对照里纵向位置最早出现偏差的块往往是整页错位的根因, 先修它。\n"
    "3. 禁止用 position:fixed/absolute 或渐变、色块去「画」出缺失的图片/照片/内容: 缺图、缺内容是资源问题, "
    "CSS 补不回来, 画假内容只会更不像 —— 这种差异请在 diagnosis 里说明并跳过。\n"
    "4. 没有把握的区域不要动; 没有列出差异的区域不要动; 宁可少改。规则不超过 30 条。\n"
    "5. html_insert 一般留空数组; 只有克隆页确实缺了一整块纯文字/表单结构时才用, position 仅支持 beforeend; "
    "禁止外链任何远程资源。\n"
    "截图里的坐标与用户给出的坐标都是页面 CSS 像素(以页面左上角为原点)。"
)

# 补丁消毒: 模型输出不可信 —— 外链资源会让离线产物回源, <script> 会改变运行时
_CSS_REMOTE_URL_RE = re.compile(r"url\(\s*['\"]?\s*(?:https?:)?//[^)]*\)", re.I)
_CSS_IMPORT_RE = re.compile(r"@import[^;]*;", re.I)
_CSS_EXPRESSION_RE = re.compile(r"expression\s*\(", re.I)
_HTML_SCRIPT_RE = re.compile(r"<script\b.*?</script\s*>|<script\b[^>]*/?>", re.I | re.S)
_HTML_REMOTE_REF_RE = re.compile(r"""(\b(?:src|href|poster|data)\s*=\s*['\"])(?:https?:)?//[^'\"]*(['\"])""", re.I)
_HTML_EVENT_ATTR_RE = re.compile(r"""\son\w+\s*=\s*(?:'[^']*'|"[^"]*"|[^\s>]+)""", re.I)


_CSS_FIXED_RE = re.compile(r"position\s*:\s*fixed\s*(?:!\s*important)?\s*;?", re.I)


def sanitize_css(css: str) -> str:
    """剥离外链 url()、@import、expression() —— 离线产物不得回源, 不得执行表达式。
    同时剥离 position:fixed: 模型常用固定定位层"画"出缺失内容, 整页截图里固定层只在首屏位置,
    且会盖住真实内容(cgnpc 实测补丁画渐变图层后两轮都大跌)。"""
    css = _CSS_IMPORT_RE.sub("", css or "")
    css = _CSS_FIXED_RE.sub("", css)
    css = _CSS_REMOTE_URL_RE.sub("none", css)
    css = _CSS_EXPRESSION_RE.sub("blocked(", css)
    return css.replace("</style", "<\\/")


def sanitize_html(fragment: str) -> str:
    """剥离 <script>、内联事件、外链引用: html_insert 只允许静态结构与样式。"""
    html = _HTML_SCRIPT_RE.sub("", fragment or "")
    html = _HTML_EVENT_ATTR_RE.sub("", html)
    html = _HTML_REMOTE_REF_RE.sub(r"\1about:blank\2", html)
    return html


def region_hints(cells, detail: dict) -> str:
    """像素差分格 → 文本线索(给模型定位差异区域, 而不是让它在整页里猜)。

    cells: pixel_calibrator.divergent_cells 的输出 [(cx, cy, rgb, dist)], 差异降序。"""
    lines = []
    ratio = (detail or {}).get("height_ratio")
    if isinstance(ratio, (int, float)) and ratio < 0.95:
        lines.append(f"- 克隆页整页高度与原站之比 {ratio:.0%}: 存在整块区域缺失/多余")
    for cx, cy, rgb, dist in (cells or [])[:8]:
        r, g, b = (int(v) for v in rgb)
        lines.append(f"- 横向 {cx:.0%} / 纵向 {cy:.0%} 处: 原站该区域为纯色 rgb({r},{g},{b}), "
                     f"克隆页色差 {dist:.0f}(0=相同)")
    return "\n".join(lines) if lines else "- (像素差分未发现可定位的纯色区域差异)"


def _downscale_copy(image_path: Path, max_edge: int) -> bytes:
    """压缩截图(PNG)控制 token 体积, 返回 bytes。"""
    with Image.open(image_path) as img:
        img = img.convert("RGB")
        img.thumbnail((max_edge, max_edge))
        with tempfile.SpooledTemporaryFile(max_size=8 * 1024 * 1024) as buf:   # 关闭临时文件(曾泄漏句柄)
            img.save(buf, format="PNG")
            buf.seek(0)
            return buf.read()




# 已确认不接受图片输入的模型(base_url + model), 进程内记忆; 命中后直接走纯文字线索模式
_TEXT_ONLY_MODELS: set = set()
_TEXT_ONLY_NOTE = ("\n\n(当前模型无法查看截图: 请只依据上面的评分、差分区域线索和 HTML 结构摘要"
                   "推断最可能的样式偏差, 宁可少改, 不要猜测大范围改动。)")


def _model_key(ai_cfg: dict) -> str:
    return f"{str(ai_cfg.get('base_url') or '').rstrip('/')}|{ai_cfg.get('model') or ''}"


def _text_only_model(ai_cfg: dict) -> bool:
    return _model_key(ai_cfg) in _TEXT_ONLY_MODELS


def _png_part(img: Image.Image) -> dict:
    import io
    buf = io.BytesIO()
    img.save(buf, format="PNG")
    return {"type": "image_url",
            "image_url": {"url": "data:image/png;base64," + base64.b64encode(buf.getvalue()).decode("ascii")}}


def focus_band(cells, page_h: int, band_h: int) -> tuple:
    """差异最集中的纵向区间(页面像素): 取前 8 个差异格纵向位置的中位数为中心。"""
    band_h = max(1, min(int(page_h), int(band_h)))
    ys = sorted(float(c[1]) for c in (cells or [])[:8])
    center = ys[len(ys) // 2] * page_h if ys else band_h / 2
    top = int(max(0, min(page_h - band_h, center - band_h / 2)))
    return top, top + band_h


def vision_images(original: Path, cloned: Path, diff_image: Path = None, cells=None) -> tuple:
    """送模型的图: 两侧整页概览 + 差异最集中区间的两侧高清裁切(+ 热力图概览)。

    旧实现把整页截图按最长边缩到 1280: 1920×8000 的页面只剩约 300px 宽, 模型读不出字, 只能凭色块猜
    (诊断里的坐标常差几十像素); 裁切图按宽缩放、保留可读分辨率, 并告知页面坐标区间, 与 DOM 线索同一坐标系。
    返回 (图片 part 列表, 图片说明文字)。"""
    edge = int(config.AI_VISION_MAX_IMAGE_EDGE)
    with Image.open(original) as o_img, Image.open(cloned) as c_img:
        o_img, c_img = o_img.convert("RGB"), c_img.convert("RGB")
        width = o_img.width
        band = int(width * 0.75)   # 裁切区间高度: 约 4:3, 缩到 1280 宽后字仍可读
        top, bottom = focus_band(cells, o_img.height, band)
        parts, notes = [], []
        for label, img in (("原站", o_img), ("克隆", c_img)):
            ov = img.copy()
            ov.thumbnail((edge, edge))
            parts.append(_png_part(ov))
            notes.append(f"第 {len(parts)} 张: {label}整页概览(宽 {img.width} 高 {img.height} 页面像素, 已缩小)")
        for label, img in (("原站", o_img), ("克隆", c_img)):
            crop = img.crop((0, min(top, img.height - 1), img.width, min(bottom, img.height)))
            if crop.width > edge:
                crop = crop.resize((edge, max(1, round(crop.height * edge / crop.width))))
            parts.append(_png_part(crop))
            notes.append(f"第 {len(parts)} 张: {label}页面纵向 {top}~{bottom}px 区间的放大裁切(差异最集中处)")
    if diff_image is not None and Path(diff_image).is_file():
        with Image.open(diff_image) as d_img:
            d_img = d_img.convert("RGB")
            d_img.thumbnail((edge, edge))
            parts.append(_png_part(d_img))
            notes.append(f"第 {len(parts)} 张: 差异热力图概览(亮处=差异大)")
    return parts, "\n".join(notes)


def _chat_vision(ai_cfg: dict, original: Path, cloned: Path,
                 html_summary: str, detail: dict, hints: str = "",
                 diff_image: Path = None, usage_out: list = None, notice: list = None,
                 cells=None, dom_hints: str = "", history: str = "") -> dict:
    """调用 OpenAI 兼容多模态接口; 返回解析后的补丁 dict。

    hints: 像素差分区域线索(region_hints); diff_image: 差异热力图;
    dom_hints: 两侧版面块对照 + 差异处元素选择器/计算样式(dom_hints_text);
    history: 前几轮补丁的结果(被回滚的补丁不要再重复)。"""
    images, image_note = vision_images(original, cloned, diff_image, cells)
    warnings = "\n".join(f"- {w}" for w in (detail or {}).get("warnings", [])) or "- (无)"
    extra = str(ai_cfg.get("user_prompt") or "").strip()
    user_text = (
        f"{image_note}\n"
        f"克隆页三通道评分: 总分 {detail.get('score', '?')} / 结构 {detail.get('structure', '?')} / "
        f"边缘 {detail.get('edge', '?')} / 文本 {detail.get('text', '?')}\n"
        f"评分告警:\n{warnings}\n\n"
        f"像素差分定位到的差异区域(按色差降序):\n{hints or '- (无)'}\n\n"
        + (f"{dom_hints}\n\n" if dom_hints else "")
        + f"克隆页 HTML 结构摘要:\n{html_summary}\n\n"
        + (f"前几轮尝试:\n{history}\n\n" if history else "")
        + (f"用户的修复要求(优先满足): {extra[:500]}\n\n" if extra else "")
        + "请只针对上面列出的差异输出 JSON 补丁。"
    )

    text_only = [_text_only_model(ai_cfg)]

    def _post(budget: int):
        if text_only[0]:
            content: Any = user_text + _TEXT_ONLY_NOTE
        else:
            content = [{"type": "text", "text": user_text}, *images]
        return requests.post(
            f"{ai_cfg['base_url']}/chat/completions",
            headers={"Authorization": f"Bearer {ai_cfg['api_key']}"},
            json={
                "model": ai_cfg["model"], "temperature": 0.2, "max_tokens": budget,
                "messages": [
                    {"role": "system", "content": _SYSTEM_PROMPT},
                    {"role": "user", "content": content},
                ],
            },
            timeout=config.AI_REQUEST_TIMEOUT,
        )

    def _call(budget: int):
        resp = _post(budget)
        if resp.status_code == 400 and not text_only[0]:
            # 纯文本模型(如 DeepSeek 官方接口)收到图片会直接 400: 降级为只发文字线索再试一次,
            # 并记住这个模型, 之后的轮次不再白发图片
            body = resp.text[:300]
            text_only[0] = True
            resp2 = _post(budget)
            if resp2.ok:
                _TEXT_ONLY_MODELS.add(_model_key(ai_cfg))
                if notice is not None:
                    notice.append(f"模型 {ai_cfg.get('model')} 不接受图片输入, 已改用纯文字线索修复"
                                  f"(效果有限, 建议在设置里换成多模态模型, 如 qwen-vl-max / gpt-4o / glm-4v)")
                resp = resp2
            else:
                raise RuntimeError(
                    f"大模型接口返回 400: {body!r}; 去掉图片后仍失败(HTTP {resp2.status_code}: "
                    f"{resp2.text[:160]!r}) — 请在设置里核对模型名与接口地址")
        if not resp.ok:
            raise RuntimeError(f"大模型接口返回 HTTP {resp.status_code}: {resp.text[:200]!r}")
        try:
            payload = resp.json()
        except ValueError:
            raise RuntimeError(
                f"上游返回非 JSON(HTTP {resp.status_code}): {resp.text[:160]!r} "
                f"— 请在模型配置中心执行三段式测试核实 base_url/model/key")
        # 每次请求都记账(升档重试也按 token 计费); 归属由 run_vision_repair 的 scope 给出
        llm_usage.record(ai_cfg, payload.get("usage") if isinstance(payload, dict) else None, kind="ai_repair")
        return payload

    # max_tokens 梯度: 推理模型的思考 token 计入补全预算, 预算太小会被
    # reasoning 全额吃掉(finish_reason=length 且 content 为空), 必须升档重试
    text, last_err = "", None
    _usage_acc = usage_out if usage_out is not None else []
    for budget in (config.AI_PATCH_MAX_TOKENS, config.AI_PATCH_MAX_TOKENS * 2):
        payload = _call(budget)
        _usage_acc.append(payload.get("usage") or {})
        choice = (payload.get("choices") or [{}])[0]
        text = ((choice.get("message") or {}).get("content") or "").strip()
        if text:
            break
        usage = payload.get("usage") or {}
        comp = usage.get("completion_tokens") or 0
        reasoning = (usage.get("completion_tokens_details") or {}).get("reasoning_tokens") or 0
        if choice.get("finish_reason") == "length" and reasoning and reasoning * 2 >= comp:
            last_err = RuntimeError(
                f"推理模型思考 token 耗尽补全预算(max_tokens={budget}, "
                f"reasoning_tokens={reasoning}) — 已自动升档到 {budget * 2} 重试; "
                f"若仍失败请更换非推理多模态模型或继续调大补全预算")
            continue
        raise RuntimeError(
            f"上游返回空补丁(finish_reason={choice.get('finish_reason') or '未知'}, "
            f"usage={usage}) — 多模态模型可能不支持图像输入, "
            f"请在模型配置中心更换多模态模型")
    if not text:
        raise last_err or RuntimeError("上游返回空补丁")
    cleaned = re.sub(r"^```(?:json)?\s*", "", text)
    cleaned = re.sub(r"\s*```$", "", cleaned).strip()
    try:
        patch = json.loads(cleaned)
    except ValueError:
        # 模型可能在 JSON 前后夹说明文字: 截取首个 { 到最后一个 } 再试
        lo, hi = cleaned.find("{"), cleaned.rfind("}")
        if lo < 0 or hi <= lo:
            raise RuntimeError(f"上游未输出 JSON 补丁: {cleaned[:160]!r}")
        patch = json.loads(cleaned[lo:hi + 1])
    if not isinstance(patch, dict):
        raise ValueError("补丁不是 JSON 对象")
    patch.setdefault("css", "")
    patch.setdefault("html_insert", [])
    return patch


def _html_summary(ws: Path, page_file: Path = None) -> str:
    """克隆页结构摘要(标签统计 + 头部片段), 控制 token。"""
    index = Path(page_file) if page_file else ws / "index.html"
    if not index.is_file():
        return "(index.html 缺失)"
    html = index.read_text(encoding="utf-8", errors="replace")
    tags = {}
    for match in re.finditer(r"<(\w+)", html):
        tags[match.group(1).lower()] = tags.get(match.group(1).lower(), 0) + 1
    top = ", ".join(f"{k}x{v}" for k, v in
                    sorted(tags.items(), key=lambda kv: -kv[1])[:18])
    title = re.search(r"<title[^>]*>(.*?)</title>", html, re.I | re.S)
    head = html[:600].replace("\n", " ")
    return (f"title: {(title.group(1).strip() if title else '(无)')}\n"
            f"标签统计: {top}\nhead 开头: {head}")


def apply_patch(ws: Path, patch: dict, round_no: int, page_file: Path = None) -> dict:
    """补丁落地: ai_patch.css 追加 + 页面注入引用与 HTML 片段。

    page_file: 真实被渲染的页面(目录型 URL 时 index.html 只是跳转桩, 补丁必须
    落到 page_dir 下的影子页, 否则注入从不生效); 缺省 index.html。
    补丁先经 sanitize_css / sanitize_html 消毒: 模型输出不可信。"""
    applied = {"css_bytes": 0, "html_inserts": 0}
    css_text = sanitize_css(str(patch.get("css") or "")).strip()
    if css_text:
        css_file = ws / "static" / "css" / "ai_patch.css"
        css_file.parent.mkdir(parents=True, exist_ok=True)
        existing = css_file.read_text(encoding="utf-8") if css_file.is_file() else ""
        block = (f"\n/* ===== AI vision repair round {round_no} ===== */\n"
                 + css_text + "\n")
        css_file.write_text(existing + block, encoding="utf-8")
        applied["css_bytes"] = len(css_text.encode("utf-8"))

    index_file = Path(page_file) if page_file else ws / "index.html"
    if index_file.is_file():
        html = index_file.read_text(encoding="utf-8", errors="replace")
        if css_text and AI_PATCH_LINK not in html:
            head = re.search(r"<head[^>]*>", html, re.I)
            insert_at = head.end() if head else 0
            html = html[:insert_at] + AI_PATCH_LINK + html[insert_at:]
        inserts = patch.get("html_insert") or []
        if isinstance(inserts, list) and inserts:
            fragments = []
            for item in inserts:
                if isinstance(item, dict) and str(item.get("html") or "").strip():
                    cleaned = sanitize_html(str(item["html"])).strip()
                    if cleaned:
                        fragments.append(cleaned)
            if fragments:
                block = AI_HTML_MARKER + "\n".join(fragments)
                if AI_HTML_MARKER not in html:
                    if "</body>" in html.lower():
                        html = re.sub(r"</body>", block + "</body>", html, count=1,
                                      flags=re.I)
                    else:
                        html = html + block
                applied["html_inserts"] = len(fragments)
        index_file.write_text(html, encoding="utf-8")
    return applied


def _snapshot(ws: Path, page_file: Path) -> dict:
    """补丁前的产物快照(页面/补丁 CSS/截图/文本), 用于复评不升时回滚。"""
    snap = {}
    for key, path in (("page", page_file), ("css", ws / "static" / "css" / "ai_patch.css"),
                      ("shot", ws / "cloned_preview.png"), ("text", ws / "cloned_text.txt"),
                      ("diff", ws / "diff_preview.png")):
        snap[key] = (path, path.read_bytes() if path.is_file() else None)
    return snap


def _restore(snap: dict):
    for path, data in snap.values():
        if data is None:
            if path.is_file():
                path.unlink()
        else:
            path.write_bytes(data)


def _ws_scope(ws) -> dict:
    """工作区目录名即任务号: 线程上下文里没有任务归属时(手动/批量修复)据此补上。"""
    name = Path(ws).name
    if llm_usage.current().get("task_id") or not name.isdigit():
        return {}
    return {"task_id": int(name)}


# 差异处克隆元素探针(在评分活页上跑): 选择器 + 页面坐标 + 关键计算样式, 给模型写可命中的规则
AI_REGION_PROBE_JS = r"""(points) => {
  const esc = (v) => (window.CSS && CSS.escape) ? CSS.escape(v) : String(v).replace(/[^\w-]/g, '');
  const selOf = (el) => {
    const path = [];
    let e = el, guard = 0;
    while (e && e !== document.body && e !== document.documentElement && guard < 5) {
      let s = e.tagName.toLowerCase();
      if (e.id && /^[A-Za-z][\w-]*$/.test(e.id)) { path.push(s + '#' + esc(e.id)); break; }
      const p = e.parentElement;
      if (p) {
        let i = 1;
        for (let q = e.previousElementSibling; q; q = q.previousElementSibling) if (q.tagName === e.tagName) i++;
        s += ':nth-of-type(' + i + ')';
      }
      path.push(s);
      e = p; guard++;
    }
    if (e === document.body) path.push('body');
    return path.reverse().join('>');
  };
  const W = document.documentElement.scrollWidth, H = document.documentElement.scrollHeight;
  const out = [], seen = new Set();
  for (const [cx, cy] of points) {
    const x = Math.round(cx * W), y = Math.round(cy * H);
    window.scrollTo(0, Math.max(0, y - innerHeight / 2));
    let el = document.elementFromPoint(Math.min(x, innerWidth - 2), y - window.scrollY);
    if (!el || el === document.body || el === document.documentElement) { out.push(null); continue; }
    // 文字行内元素向上取到块级容器: 规则要落在能管尺寸/背景的元素上
    for (let k = 0; k < 3 && el.parentElement && el.parentElement !== document.body
         && getComputedStyle(el).display === 'inline'; k++) el = el.parentElement;
    const sel = selOf(el);
    if (seen.has(sel)) continue;
    seen.add(sel);
    const r = el.getBoundingClientRect(), cs = getComputedStyle(el);
    const bg = cs.backgroundImage && cs.backgroundImage !== 'none' ? cs.backgroundImage.slice(0, 60) : '';
    out.push({sel, tag: el.tagName.toLowerCase(), at: [cx, cy],
              rect: [Math.round(r.left + scrollX), Math.round(r.top + scrollY), Math.round(r.width), Math.round(r.height)],
              css: {display: cs.display, position: cs.position, margin: cs.margin, padding: cs.padding,
                    font: cs.fontSize + '/' + cs.lineHeight, color: cs.color, bg: cs.backgroundColor, bgimg: bg},
              text: (el.innerText || '').replace(/\s+/g, ' ').trim().slice(0, 40)});
  }
  return out;
}"""


def layout_hints(orig_map, clone_map, limit: int = 12) -> list:
    """两侧版面块图(按结构路径对齐)的坐标偏差: 纵向最早出现偏差、且没有更深偏差后代的块在前。

    返回文字行列表。错位是整页低分的头号原因(Top1000 第三轮归类), 而纵向位置最早偏离的块通常就是根因。"""
    orig = {e[0]: e[1:5] for e in orig_map or [] if isinstance(e, (list, tuple)) and len(e) >= 5}
    clone = {e[0]: e[1:5] for e in clone_map or [] if isinstance(e, (list, tuple)) and len(e) >= 5}
    bad = {}
    for k, (oy, oh, ox, ow) in orig.items():
        c = clone.get(k)
        if c is None:
            continue
        cy, ch, cx, cw = c
        if abs(cy - oy) > 8 or abs(ch - oh) > 8 or abs(cx - ox) > 8 or abs(cw - ow) > 8:
            bad[k] = (oy, oh, ox, ow, cy, ch, cx, cw)
    keys = sorted(bad)
    leaves = [k for i, k in enumerate(keys) if not (i + 1 < len(keys) and keys[i + 1].startswith(k + ">"))]
    leaves.sort(key=lambda k: bad[k][0])
    lines = []
    for k in leaves[:limit]:
        oy, oh, ox, ow, cy, ch, cx, cw = bad[k]
        lines.append(f"- {k}: 原站 x={ox} y={oy} 宽={ow} 高={oh} / 克隆 x={cx} y={cy} 宽={cw} 高={ch}")
    missing = sorted((v[0], k, v[1]) for k, v in orig.items() if k not in clone and v[1] >= 40)
    top_missing = [k for i, (_y, k, _h) in enumerate(missing)
                   if not any(k.startswith(m + ">") for _y2, m, _h2 in missing[:i])][:5]
    for k in top_missing:
        oy, oh, ox, ow = orig[k]
        lines.append(f"- {k}: 原站有(y={oy} 高={oh}), 克隆里找不到这个块(结构不同或被移除)")
    return lines


def dom_hints_text(orig_map, clone_map, probed) -> str:
    """模型看的 DOM 线索: 版面块坐标对照 + 差异处元素(选择器/坐标/样式)。"""
    parts = []
    lay = layout_hints(orig_map, clone_map)
    if lay:
        parts.append("两侧版面块坐标对照(只列有偏差的块, 纵向位置从上到下; 选择器可直接用于 CSS):\n" + "\n".join(lay))
    rows = []
    for m in probed or []:
        if not m or not m.get("sel"):
            continue
        if any(ch in m["sel"] for ch in "<{};"):
            continue
        x, y, w, h = m.get("rect") or [0, 0, 0, 0]
        css = m.get("css") or {}
        style = ", ".join(f"{k}={v}" for k, v in css.items() if v)
        txt = f" 文字「{m['text']}」" if m.get("text") else ""
        rows.append(f"- {m['sel']} <{m.get('tag')}> x={x} y={y} 宽={w} 高={h}; {style}{txt}")
    if rows:
        parts.append("差异区域在克隆页上命中的元素(选择器/页面坐标/计算样式):\n" + "\n".join(rows[:10]))
    return "\n\n".join(parts)


def _history_line(rec: dict) -> str:
    css_rules = rec.get("css_head") or ""
    if rec.get("skipped"):
        return f"- 第 {rec['round']} 轮补丁为空"
    if rec.get("rolled_back"):
        return (f"- 第 {rec['round']} 轮补丁使分数 {rec.get('score_before')}→{rec.get('score_after')}, 已回滚(不要重复这些改法): "
                f"{css_rules}")
    return f"- 第 {rec['round']} 轮补丁已保留, 分数 {rec.get('score_before')}→{rec.get('score_after')}: {css_rules}"


def _read_layout_map(ws: Path):
    f = Path(ws) / "layout_map.json"
    if not f.is_file():
        return None
    try:
        return json.loads(f.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None


_CSS_BLOCK_SPLIT_MAX = 16   # 就地预评最多逐条试的规则块数(每条一次截图+评分, 约 1~3s)


def split_css_rules(css: str) -> list:
    """按顶层花括号把 CSS 切成独立规则块(@media 等嵌套块整体算一条)。"""
    out, depth, start = [], 0, 0
    for i, ch in enumerate(css or ""):
        if ch == "{":
            depth += 1
        elif ch == "}":
            depth -= 1
            if depth == 0:
                block = css[start:i + 1].strip()
                if block and "{" in block:
                    out.append(block)
                start = i + 1
            depth = max(depth, 0)
    return out


def screen_rules(rules: list, base: float, try_css, gain: float, log=None) -> tuple:
    """活页就地预评挑规则: 整份 → 不升则逐条 → 有正贡献的合起来再评。返回 (选中规则, 预评分, 明细)。"""
    trail: dict = {"base": base}
    if not rules:
        return [], None, trail
    s_all = try_css("\n".join(rules))
    trail["all"] = s_all
    if s_all is not None and s_all > base + gain:
        return list(rules), s_all, trail
    singles = []
    for r in rules[:_CSS_BLOCK_SPLIT_MAX]:
        singles.append(try_css(r))
    trail["singles"] = singles
    good = [r for r, sc in zip(rules, singles) if sc is not None and sc > base + 0.05]   # 正贡献(高于预评噪声)
    if not good:
        return [], None, trail
    if len(good) > 1:
        s_union = try_css("\n".join(good))
        trail["union"] = s_union
        if s_union is not None and s_union > base + gain:
            return good, s_union, trail
    best_i = max((i for i, sc in enumerate(singles) if sc is not None), key=lambda i: singles[i])
    if singles[best_i] > base + gain:
        return [rules[best_i]], singles[best_i], trail
    return [], None, trail


def _run_live(ws: Path, ai_cfg: dict, detail: dict, log, render_and_score, page_file: Path,
              engine, report: dict) -> dict:
    """活页规划版闭环(给出 engine 时): 每次整页渲染评分后, 在同一活页上问模型要补丁并逐条就地预评,
    只把有净提升的规则落盘, 再用下一次整页渲染确认(确认渲染同时规划下一轮)。
    N 轮约 N+1 次整页渲染, 与旧流程相同; 坏规则在预评里就被筛掉, 不再整份补丁一起回滚。"""
    min_gain = float(getattr(config, "AI_REPAIR_MIN_GAIN", 0.0))
    orig_map = _read_layout_map(ws)
    rounds = report["rounds"]
    max_rounds = int(config.AI_REPAIR_MAX_ROUNDS)

    state = {"best": None}

    def plan_on_live(probe, cur_detail, try_css, round_no, confirm):
        best_now, score_now = state["best"], (cur_detail or {}).get("score")
        if best_now is None:
            log("AI-VISION", f"修复前同口径复评: {score_now}%(存档 {detail.get('score')}%), 以此为比较基线")
        elif confirm and (score_now is None or score_now <= best_now + min_gain
                          or score_now >= config.AI_REPAIR_TARGET_SCORE):
            return   # 确认渲染: 补丁没提升(会回滚后重新规划)或已达标, 不必在这张页上再问模型
        cells = None
        with suppress(Exception):
            cells = engine._region_cells()
        hints = region_hints(cells, cur_detail or {})
        dom = ""
        with suppress(Exception):
            dom = dom_hints_text(orig_map, probe.get("clone_map"), probe.get("result"))
        history = "\n".join(_history_line(r) for r in rounds if "round" in r and "error" not in r)
        log("AI-VISION", f"第 {round_no}/{max_rounds} 轮: 提交原站/克隆截图、差异区域与 DOM 线索给大模型分析")
        used, notice = [], []
        try:
            with llm_usage.scope(**_ws_scope(ws), kind="ai_repair"), llm_usage.step(f"视觉修复第 {round_no} 轮"):
                patch = _chat_vision(ai_cfg, ws / "original_preview.png", ws / "cloned_preview.png",
                                     _html_summary(ws, page_file), cur_detail or {}, hints=hints,
                                     diff_image=ws / "diff_preview.png", usage_out=used, notice=notice,
                                     cells=cells, dom_hints=dom, history=history)
        except Exception as exc:
            probe["plan"] = {"error": f"{type(exc).__name__}: {str(exc)[:240]}"}
            return
        for n in notice:
            log("AI-VISION", n)
            report["text_only"] = True
        css = sanitize_css(str(patch.get("css") or "")).strip()
        rules = split_css_rules(css)
        base = cur_detail.get("score") or 0
        chosen, pre, trail = screen_rules(rules, base, try_css, min_gain)
        if rules:
            log("AI-VISION", f"就地预评: 候选 {len(rules)} 条规则, 整份 {trail.get('all')}%(当前 {base}%), "
                             f"选中 {len(chosen)} 条" + (f", 预评 {pre}%" if pre is not None else ""))
        inserts = patch.get("html_insert") if not rules else []   # 有 CSS 时只用预评过的 CSS
        probe["plan"] = {"patch": {"css": "\n".join(chosen), "html_insert": inserts or []},
                         "diagnosis": str(patch.get("diagnosis") or "")[:500],
                         "notes": str(patch.get("notes") or "")[:300],
                         "candidates": len(rules), "chosen": len(chosen), "pre_score": pre,
                         "css_head": re.sub(r"\s+", " ", css)[:400]}

    def render(plan_round, confirm=False):
        probe = {"points": []}
        cells = None
        with suppress(Exception):
            cells = engine._region_cells()
        probe["points"] = [[float(c[0]), float(c[1])] for c in (cells or [])[:8]]
        if plan_round:
            probe["live"] = lambda d, try_css: plan_on_live(probe, d, try_css, plan_round, confirm)
        engine._ai_probe = probe
        try:
            d, _f, _r = render_and_score()
        finally:
            engine._ai_probe = None
        return d, probe.get("plan")

    snap0 = _snapshot(ws, page_file)
    cur, plan = render(1)
    if cur is None or cur.get("score") is None:
        _restore(snap0)
        log("AI-VISION", "修复前复评失败, 无法在同一口径下比较, 本次不修改产物")
        report["error"] = "修复前复评失败"
        return report
    report["trigger_score"] = report["baseline_measured"] = best = state["best"] = cur.get("score")
    kept_any = False
    for round_no in range(1, max_rounds + 1):
        if plan is None:
            break
        if plan.get("error"):
            log("AI-VISION", f"大模型调用失败: {plan['error']}")
            rounds.append({"round": round_no, "error": plan["error"]})
            break
        log("AI-VISION", f"诊断: {plan.get('diagnosis') or '(未提供)'}")
        rec = {"round": round_no, "diagnosis": plan.get("diagnosis"), "notes": plan.get("notes"),
               "css_head": plan.get("css_head"), "candidates": plan.get("candidates"),
               "chosen": plan.get("chosen"), "pre_score": plan.get("pre_score"), "score_before": best}
        snap = _snapshot(ws, page_file)
        applied = apply_patch(ws, plan["patch"], round_no, page_file=page_file)
        rec["applied"] = applied
        if not applied["css_bytes"] and not applied["html_inserts"]:
            log("AI-VISION", "没有通过就地预评的规则(或补丁为空), 本轮不改页面")
            rec.update(score_after=None, skipped=True)
            rounds.append(rec)
            if round_no >= max_rounds:
                break
            cur, plan = render(round_no + 1)   # 同一页面再问一次(带上本轮结果)
            continue
        log("AI-VISION", f"补丁已注入: CSS {applied['css_bytes']} 字节 / HTML 片段 {applied['html_inserts']} 个, 整页重渲染确认")
        new, plan_next = render(round_no + 1 if round_no < max_rounds else 0, confirm=True)
        score = new.get("score") if new else None
        rec.update(score_after=score, rolled_back=False)
        rounds.append(rec)
        if score is not None and score > best + min_gain:
            log("AI-VISION", f"复评: {score}% (此前 {best}%), 保留")
            best, kept_any, plan = score, True, plan_next
            state["best"] = best
            if score >= config.AI_REPAIR_TARGET_SCORE:
                log("AI-VISION", f"已达目标分 {config.AI_REPAIR_TARGET_SCORE:.0f}%, 闭环结束")
                break
            continue
        _restore(snap)
        rec["rolled_back"] = True
        log("AI-VISION", f"补丁未提升({best}→{score}), 已回滚到补丁前产物")
        if new is None or round_no >= max_rounds:
            break
        cur, plan = render(round_no + 1)   # 回滚后的页面上重新规划(模型能看到上一轮被回滚的规则)
    report["final_score"] = best
    report["improved"] = kept_any
    return report


def run_vision_repair(ws: Path, ai_cfg: dict, detail: dict, log,
                      render_and_score, page_file: Path = None,
                      region_cells=None, engine=None, measure_first: bool = False) -> dict:
    """视觉闭环主循环。render_and_score: () -> (detail, failed_local, remote)。

    - page_file: 真实渲染页(目录型 URL 的影子页); 缺省 index.html;
    - region_cells: pixel_calibrator.divergent_cells 的输出, 作为模型的区域线索;
    - engine: 评分所在的引擎实例(可选): 给出时每次复评在活页上顺带探测差异处元素与版面块, 作为模型的 DOM 线索;
    - measure_first: 先用同一个 render_and_score 不打补丁复评一次作为比较基线。存档分数可能出自另一口径
      (头条分取两轨/静态版最优、管线里评分环境与手动修复不同), 拿补丁后的实测分与它比会把每个补丁都判成
      "大跌"(实测 84.8→26.1 两轮全回滚), 或把更低的分写回 —— 比较必须同口径;
    - 回滚守卫: 每轮补丁前快照页面/CSS/截图/文本, 复评没有超过基线 AI_REPAIR_MIN_GAIN 即整体恢复
      —— 与像素校准同一套"必须净提升"语义, 坏补丁不会留在产物里。"""
    page_file = Path(page_file) if page_file else ws / "index.html"
    report = {"model": ai_cfg["model"], "trigger_score": detail.get("score"),
              "stored_score": detail.get("score"), "rounds": [], "final_score": None}
    if engine is not None and getattr(config, "AI_REPAIR_LIVE_SCREEN", True):
        report = _run_live(ws, ai_cfg, detail, log, render_and_score, page_file, engine, report)
        (ws / "ai_repair_report.json").write_text(
            json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8")
        log("AI-VISION", f"视觉闭环完成: 最终评分 {report.get('final_score')}% "
                         f"(修复前 {report.get('trigger_score')}%), 报告已写入 ai_repair_report.json")
        return report
    min_gain = float(getattr(config, "AI_REPAIR_MIN_GAIN", 0.0))
    probe = None
    orig_map = _read_layout_map(ws) if engine is not None else None

    def _render(cells):
        nonlocal probe
        if engine is not None:
            probe = {"points": [[float(c[0]), float(c[1])] for c in (cells or [])[:8]]}
            engine._ai_probe = probe
        try:
            return render_and_score()
        finally:
            if engine is not None:
                engine._ai_probe = None

    def _cells():
        if engine is not None:
            with suppress(Exception):
                return engine._region_cells()
        return region_cells

    if measure_first:
        snap0 = _snapshot(ws, page_file)
        base_detail, _f, _r = _render(region_cells)
        if base_detail is None or base_detail.get("score") is None:
            _restore(snap0)
            log("AI-VISION", "修复前复评失败, 无法在同一口径下比较, 本次不修改产物")
            report["error"] = "修复前复评失败"
            report["final_score"] = None
            (ws / "ai_repair_report.json").write_text(
                json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8")
            return report
        log("AI-VISION", f"修复前同口径复评: {base_detail.get('score')}%(存档 {detail.get('score')}%), 以此为比较基线")
        detail = base_detail
        report["trigger_score"] = base_detail.get("score")
        report["baseline_measured"] = base_detail.get("score")
        region_cells = _cells()

    best_score = detail.get("score")
    kept_any = False
    for round_no in range(1, config.AI_REPAIR_MAX_ROUNDS + 1):
        log("AI-VISION", f"第 {round_no}/{config.AI_REPAIR_MAX_ROUNDS} 轮: "
                         f"提交原站/克隆截图、差异区域与 DOM 线索给大模型分析")
        hints = region_hints(region_cells, detail or {})
        dom = ""
        if probe:
            with suppress(Exception):
                dom = dom_hints_text(orig_map, probe.get("clone_map"), probe.get("result"))
        history = "\n".join(_history_line(r) for r in report["rounds"] if "round" in r and "error" not in r)
        used, notice = [], []
        try:
            with llm_usage.scope(**_ws_scope(ws), kind="ai_repair"), llm_usage.step(f"视觉修复第 {round_no} 轮"):
                patch = _chat_vision(ai_cfg, ws / "original_preview.png",
                                     ws / "cloned_preview.png",
                                     _html_summary(ws, page_file), detail or {},
                                     hints=hints, diff_image=ws / "diff_preview.png", usage_out=used,
                                     notice=notice, cells=region_cells, dom_hints=dom, history=history)
        except Exception as exc:
            log("AI-VISION", f"大模型调用失败: {type(exc).__name__}: {str(exc)[:200]}")
            report["rounds"].append({"round": round_no, "error": str(exc)[:300]})
            break
        for n in notice:
            log("AI-VISION", n)
            report["text_only"] = True
        diagnosis = str(patch.get("diagnosis") or "")[:500]
        log("AI-VISION", f"诊断: {diagnosis or '(未提供)'}")
        snap = _snapshot(ws, page_file)
        applied = apply_patch(ws, patch, round_no, page_file=page_file)
        log("AI-VISION", f"补丁已注入: CSS {applied['css_bytes']} 字节 / "
                         f"HTML 片段 {applied['html_inserts']} 个")
        css_head = re.sub(r"\s+", " ", sanitize_css(str(patch.get("css") or "")))[:400]
        if not applied["css_bytes"] and not applied["html_inserts"]:
            log("AI-VISION", "补丁为空(或消毒后无有效内容), 本轮跳过复评")
            report["rounds"].append({"round": round_no, "diagnosis": diagnosis,
                                     "applied": applied, "score_before": best_score,
                                     "score_after": None, "skipped": True})
            continue
        new_detail, _failed, _remote = _render(region_cells)
        round_record = {
            "round": round_no, "diagnosis": diagnosis,
            "notes": str(patch.get("notes") or "")[:300],
            "applied": applied, "css_head": css_head,
            "score_before": best_score,
            "score_after": new_detail.get("score") if new_detail else None,
            "rolled_back": False,
        }
        report["rounds"].append(round_record)
        if new_detail is None:
            log("AI-VISION", "复评渲染失败, 回滚本轮补丁并终止闭环")
            _restore(snap)
            round_record["rolled_back"] = True
            break
        score = new_detail.get("score")
        log("AI-VISION", f"复评: {score}% (此前 {best_score}%)")
        improved = score is not None and (best_score is None or score > best_score + min_gain)
        if improved:
            best_score = score
            report["final_score"] = score
            detail = new_detail
            kept_any = True
            region_cells = _cells()
        else:
            # 回滚守卫: 补丁没有净提升 → 恢复补丁前的页面/CSS/截图/文本/热力图
            _restore(snap)
            round_record["rolled_back"] = True
            log("AI-VISION", f"补丁未提升({best_score}→{score}), 已回滚到补丁前产物")
        if score is not None and improved and score >= config.AI_REPAIR_TARGET_SCORE:
            log("AI-VISION", f"已达目标分 {config.AI_REPAIR_TARGET_SCORE:.0f}%, 闭环结束")
            break
    report["final_score"] = best_score if best_score is not None else report["final_score"]
    report["improved"] = kept_any
    (ws / "ai_repair_report.json").write_text(
        json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8")
    log("AI-VISION", f"视觉闭环完成: 最终评分 {report['final_score']}% "
                     f"(修复前 {report['trigger_score']}%), 报告已写入 ai_repair_report.json")
    return report


class RepairNotApplicable(Exception):
    """任务不适用视觉修复(给用户看的原因)。"""


def _headline_after(stats: dict, old_head, track_score):
    """补丁有净提升后的头条分: 与管线同一口径(静态版交付报静态版分, 否则两轨取优), 且只升不降。"""
    if stats.get("preview_track") == "static":
        cand = track_score
    else:
        fid = stats.get("fidelity_score")
        cand = max(x for x in (track_score, fid) if isinstance(x, (int, float)))
    pen = stats.get("interaction_penalty")
    if isinstance(pen, (int, float)) and pen > 0:   # 交互可用检查的扣分(点不动的控件)补丁改不了, 照扣
        cand = round(max(0.0, cand - pen), 1)
    return max(cand, old_head) if isinstance(old_head, (int, float)) else cand


def repair_task(task: dict, ws: Path, batch_cfg: dict, ai_cfg: dict, db, bus, pool, log) -> dict:
    """对已完成的克隆任务执行一次 AI 视觉修复(手动/批量/实验室三个入口共用, 阻塞)。

    旧实现三处各自新建引擎就复评, 有三个缺陷叠加:
      1) 新实例用 DEFAULT 策略包、不遮罩广告位、不按原站逐屏补拍 —— 复评口径与管线不同, JS 驱动站复评直接
         掉到 20~40 分, 于是每个补丁都被判"大跌"回滚(修了等于没修);
      2) 修完把交互轨分写回头条分 —— 头条分取的是两轨/静态版最优, 交互轨低的站修完显示 80→20;
      3) 界面生成任务的分数是需求符合度(shot-fit), 拿像素分去比必然"下降"。
    现在: 恢复管线评分环境 → 同口径复评基线 → 补丁必须净提升才保留 → 头条分按管线口径重算且只升不降。
    返回报告(附 headline_before / headline_after / changed)。"""
    from core import cloner_engine
    if str(task.get("target_url") or "").startswith("uir:"):
        raise RepairNotApplicable("界面生成任务的分数是需求符合度, 不适用视觉修复(会按像素重评而误判); "
                                  "请在界面生成里继续修改")
    tid = task["id"]
    detail = {}
    detail_file = ws / "similarity_detail.json"
    if detail_file.is_file():
        with suppress(ValueError, OSError):
            detail = json.loads(detail_file.read_text(encoding="utf-8")) or {}
    try:
        stats = json.loads(task.get("stats_json") or "{}") or {}
    except ValueError:
        stats = {}
    old_head = task.get("similarity_score")
    engine = cloner_engine.ClonerEngine(tid, db, bus, pool)
    engine.ws = Path(ws)   # 以任务登记的工作区为准(默认与 WORKSPACE_ROOT/<id> 相同)
    engine.cfg = dict(batch_cfg or {})
    engine.bind_target(task["target_url"])   # 目录型 URL: 补丁要落到影子页
    vp_name = engine.restore_score_state()
    viewport = config.VIEWPORTS.get(vp_name, config.VIEWPORTS["desktop"])
    ua = engine.cfg.get("user_agent") or config.DEFAULT_USER_AGENT
    device = dict(config.PHONE_DEVICE) if engine.cfg.get("device") == "phone" else {}
    with pool.context(viewport={"width": viewport["width"], "height": viewport["height"]},
                      user_agent=ua, **device) as ctx:
        render_and_score = engine._make_render_and_score(ctx)
        report = run_vision_repair(ws, ai_cfg, detail, log, render_and_score,
                                   page_file=engine._main_page_file(),
                                   region_cells=engine._region_cells(),
                                   engine=engine, measure_first=True)
    report["headline_before"] = old_head
    report["headline_after"] = old_head
    report["changed"] = False
    final = report.get("final_score")
    if report.get("improved") and isinstance(final, (int, float)):
        head = _headline_after(stats, old_head, final)
        key = "static_score" if stats.get("preview_track") == "static" else "interactive_score"
        prev = stats.get(key)
        stats[key] = max(final, prev) if isinstance(prev, (int, float)) else final
        stats["ai_repair"] = {"before": report.get("trigger_score"), "after": final,
                              "kept_rounds": sum(1 for r in report["rounds"]
                                                 if r.get("score_after") is not None and not r.get("rolled_back"))}
        report["headline_after"] = head
        report["changed"] = True
        db.update_task(tid, similarity_score=head, stats_json=json.dumps(stats, ensure_ascii=False))
        if detail:
            d = dict(detail)
            if isinstance(d.get("score"), (int, float)):
                d["score"] = max(d["score"], final)
            d["ai_repair"] = {k: report.get(k) for k in ("rounds", "final_score", "baseline_measured")
                              if report.get(k) is not None}
            with suppress(OSError):
                detail_file.write_text(json.dumps(d, ensure_ascii=False, indent=2), encoding="utf-8")
    return report
