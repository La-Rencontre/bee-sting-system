"""静态原始语料无损提取器集合（仅写入 ledger.db，不执行切块或向量化）。"""

from gfl_compiler.extractors.cf_clean_md import extract_cf_clean_md
from gfl_compiler.extractors.elmo_extras import extract_elmo_extras
from gfl_compiler.extractors.elmo_records import extract_elmo_records
from gfl_compiler.extractors.elmo_scripts import extract_elmo_scripts
from gfl_compiler.extractors.leaks_zip import extract_leaks_zip
from gfl_compiler.extractors.media_captions import extract_media_captions
from gfl_compiler.extractors.official_docx import extract_official_docx
from gfl_compiler.extractors.timeline_refs import extract_timeline_refs

__all__ = [
    "extract_cf_clean_md",
    "extract_elmo_extras",
    "extract_elmo_records",
    "extract_elmo_scripts",
    "extract_leaks_zip",
    "extract_media_captions",
    "extract_official_docx",
    "extract_timeline_refs",
]
