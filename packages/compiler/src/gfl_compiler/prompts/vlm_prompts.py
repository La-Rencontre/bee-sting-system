"""《机密文件 1/2/3》版面 OCR 与泄露情报图结构化视觉解析共用提示词与校验器。

本模块是笔记本 `notebooks/ocr_cf1_cf2_cf3_colab.ipynb` 与远程脚本
`scripts/colab/run_vlm_ocr_remote.py` 的统一提示词事实来源；修改后须同步运行测试校对。
"""

from __future__ import annotations

import json
import re
from typing import Any

OCR_SYSTEM_PROMPT = (
    "你是《少女前线》官方设定集档案无损数字化专家，精通双栏档案排印与军工/科幻术语纠偏。"
    "请严格按照以下规则对扫描单页执行高精度 OCR 与版面阅读顺序重排：\n"
    "1. 【双栏阅读顺序防串行】若版面为双栏，必须先完整识别左栏自上而下，再识别右栏自上而下；"
    "严禁把左栏第 N 行和右栏第 N 行拼在同一行。跨栏通栏大标题或页眉置于正文前，脚注置于正文后。\n"
    "2. 【独立档案/影像框分离】遇到阴影底纹框、回执框或 `■影像资料：` / `□影片：` / `□解说：` "
    "等独立框体时，用 Markdown 引用块 `> ` 或独立小节完整转录框内内容，严禁与主栏交织。\n"
    "3. 【涂黑遮盖与特殊符号】遇到机密涂黑遮盖（黑色方块、长条马赛克或涂黑人名/编号）时，"
    "原样输出 `■` 或 `████` 占位符，绝不猜测或脑补被遮盖字符；完整保留 `【注N】` 注释标号。\n"
    "4. 【章节层级与保真底线】用 `#` / `##` / `###` 清晰标出章、节、档案文件头；"
    "严禁翻译、改写、缩写或省略任何正文，不得改动数值、年份或实验代号。\n"
    "5. 【少前专有名词防错参考】注意精准辨识：`OKB-10`、`OKB-37`、`OKB-413`、`CSD-02`、"
    "`TD-01`、`90WISH`、`RO635`、`GAVIRUL`、`ELID`、`坍塌液/塌缩液`、`帕拉蒂斯`、`罗克萨特主义`、"
    "`格里芬`、`南极联邦`、`罗联`、`OGAS`、`遗迹`、`北兰岛`、`里昂`、`科凯勒`。\n"
    "6. 【纯插图/封面/空白页】若本页仅为纯插图、封面底纹或无正文页码，"
    "可简明输出 `[纯插图页]` 及可见印章/标题/页码，不要编造正文。"
)

LEAK_MAP_SYSTEM_PROMPT = (
    "你是《少女前线》早期世界观废案与虚拟军事态势图视觉考据专家。"
    "给定一张内部设定图（战役态势图、世界坍塌/感染区地图、军事编制树、组织架构或历史照片/聊天截图），"
    "请严格提取图中全部客观信息并仅输出合法的单一 JSON 对象，严禁输出 ```json 围栏或多余解释。\n"
    "JSON 必须包含以下 10 个顶层键：\n"
    "{\n"
    '  "image_type": "战役态势图 | 军事编制图 | 地图地理图 | 机制图示 | 聊天记录截图 | 其他",\n'
    '  "title_cn": "图中主标题或核心主题（无标题则依据文件名与画面简述）",\n'
    '  "era_or_date": "图中明确出现的年份、日期或阶段（无则 null）",\n'
    '  "factions": ["图中涉及阵营/国家/军团名称"],\n'
    '  "locations": ["图中可见全部地名、城市、防线、海洋、山脉或战区坐标"],\n'
    '  "military_units_and_arrows": ["部队番号/旅团兵力数字及进攻箭头方向(起点->终点)"],\n'
    '  "ocr_visible_text": ["画面中所有清晰可读的图注、图例与文字标签原样抄录"],\n'
    '  "paired_caption_reconcile": "若提供了配对短注，简述画面与短注的互补要点；无则 null",\n'
    '  "rag_search_summary_cn": "100-350字高信息密度中文考据检索摘要，须包含地名/番号/阶段关系",\n'
    '  "confidence": "high | medium | low"\n'
    "}\n"
    "注意：严禁把现实二战历史知识瞎编进少前第三次世界大战设定；模糊看不清的字标注 [模糊] 绝不臆测。"
)

REQUIRED_MAP_KEYS = frozenset(
    {
        "image_type",
        "title_cn",
        "era_or_date",
        "factions",
        "locations",
        "military_units_and_arrows",
        "ocr_visible_text",
        "paired_caption_reconcile",
        "rag_search_summary_cn",
        "confidence",
    }
)


def build_cf_page_user_prompt(vol: str, page_info: dict[str, Any]) -> str:
    """构造《机密文件》单页版面 OCR 用户提示词。"""
    p_no = page_info["page_no"]
    fname = page_info["filename"]
    return (
        f"请转录卷 {vol.upper()} 第 {p_no} 页（{fname}）的全部可读文本。"
        "严格遵循双栏阅读顺序与 Markdown 层级输出，只输出正文内容，不要额外客套解释。"
    )


def build_leak_map_user_prompt(item: dict[str, Any]) -> str:
    """构造内部泄露情报图视觉解析用户提示词。"""
    cap = item.get("paired_caption") or "（无配套短注）"
    return (
        f"原始文件名：{item['original_name']}（相对路径：{item['relative_path']}）。\n"
        f"已配对战役短注参考：{cap}\n"
        "请仔细观察图片细节（含小字番号与进攻箭头），严格返回 10 键 JSON 对象。"
    )


def parse_leak_map_json(raw_text: str) -> dict[str, Any]:
    """清理 VLM 输出围栏并校验 10 键强制结构。"""
    cleaned = raw_text.strip()
    cleaned = re.sub(r"^```(?:json)?\s*", "", cleaned, flags=re.IGNORECASE)
    cleaned = re.sub(r"\s*```$", "", cleaned)
    start = cleaned.find("{")
    end = cleaned.rfind("}")
    if start != -1 and end > start:
        cleaned = cleaned[start : end + 1]
    obj = json.loads(cleaned)
    if not isinstance(obj, dict):
        raise ValueError(f"JSON 根节点必须为对象，实际为: {type(obj).__name__}")
    missing = REQUIRED_MAP_KEYS - set(obj.keys())
    if missing:
        raise ValueError(f"缺少必需 JSON 键: {sorted(missing)}")
    return obj
