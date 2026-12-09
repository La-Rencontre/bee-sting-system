"""云端 VLM 视觉解析与编排共用提示词模块（单一事实来源）。"""

from gfl_compiler.prompts.vlm_prompts import (
    LEAK_MAP_SYSTEM_PROMPT,
    OCR_SYSTEM_PROMPT,
    REQUIRED_MAP_KEYS,
    build_cf_page_user_prompt,
    build_leak_map_user_prompt,
    parse_leak_map_json,
)

__all__ = [
    "LEAK_MAP_SYSTEM_PROMPT",
    "OCR_SYSTEM_PROMPT",
    "REQUIRED_MAP_KEYS",
    "build_cf_page_user_prompt",
    "build_leak_map_user_prompt",
    "parse_leak_map_json",
]
