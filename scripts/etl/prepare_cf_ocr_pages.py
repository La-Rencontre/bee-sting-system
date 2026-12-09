"""《机密文件 1/2/3》高清扫描页物理体检、精准裁切与 Colab OCR 备料脚本。"""

from __future__ import annotations

import argparse
import io
import json
import sqlite3
import zipfile
from pathlib import Path
from typing import Any

import numpy as np
import pymupdf
import yaml
from PIL import Image

REPO_ROOT = Path(__file__).resolve().parents[2]


def _page_ink_stats(img: Image.Image) -> tuple[float, float, bool]:
    """计算页面灰度均值、标准差并按保守阈值判定是否纯白空白页。"""
    gray = np.asarray(img.convert("L"), dtype=np.float32)
    mean_v = float(gray.mean())
    std_v = float(gray.std())
    is_blank = mean_v >= 253.8 and std_v <= 4.0
    return round(mean_v, 2), round(std_v, 2), is_blank


def _prepare_cf1(
    pdf_path: Path,
    out_dir: Path,
    *,
    dpi: int = 300,
) -> dict[str, Any]:
    """渲染《机密文件 1》24 页竖版 PDF 为 300 DPI 单页 PNG，并输出文本层体检数据。"""
    out_dir.mkdir(parents=True, exist_ok=True)
    doc = pymupdf.open(pdf_path)

    total_chars = 0
    zero_text_pages: list[int] = []
    probe_pages: dict[str, Any] = {}
    pages_manifest: list[dict[str, Any]] = []

    for p_idx, page in enumerate(doc, 1):
        txt = page.get_text("text")
        total_chars += len(txt.strip())
        if not txt.strip():
            zero_text_pages.append(p_idx)

        if p_idx in {1, 5, 10, 20, len(doc)}:
            blocks = page.get_text("blocks")
            mid_x = page.rect.width / 2.0
            left_b = sum(1 for b in blocks if b[2] < mid_x + 15)
            right_b = sum(1 for b in blocks if b[0] > mid_x - 15)
            span_b = len(blocks) - left_b - right_b
            imgs = page.get_images(full=True)
            im_dims = []
            for im in imgs[:2]:
                bi = doc.extract_image(im[0])
                im_dims.append(
                    {
                        "w": bi["width"],
                        "h": bi["height"],
                        "est_dpi_x": round(bi["width"] / (page.rect.width / 72.0), 1),
                        "est_dpi_y": round(bi["height"] / (page.rect.height / 72.0), 1),
                    }
                )
            probe_pages[f"page_{p_idx}"] = {
                "width_pt": round(page.rect.width, 2),
                "height_pt": round(page.rect.height, 2),
                "aspect": round(page.rect.width / page.rect.height, 3),
                "blocks_total": len(blocks),
                "left_col_blocks": left_b,
                "right_col_blocks": right_b,
                "spanning_blocks": span_b,
                "embedded_images": im_dims,
                "text_sample_200": txt[:200],
            }

        pix = page.get_pixmap(dpi=dpi, alpha=False)
        img = Image.frombytes("RGB", (pix.width, pix.height), pix.samples)
        mean_v, std_v, is_blank = _page_ink_stats(img)
        filename = f"cf1_p{p_idx:03d}.png"
        img.save(out_dir / filename, format="PNG")
        pages_manifest.append(
            {
                "page_no": p_idx,
                "filename": filename,
                "source_page": p_idx,
                "side": "single",
                "width_px": pix.width,
                "height_px": pix.height,
                "gray_mean": mean_v,
                "gray_std": std_v,
                "is_cover": p_idx in {1, len(doc)},
                "is_blank": is_blank,
            }
        )

    page_count = len(doc)
    doc.close()

    manifest = {
        "volume": "cf1",
        "title": "格里芬内部档案设定集 1（中文扫描版）",
        "source_selection_rationale": (
            "设 1 PDF 共 24 页竖版单页（~614×900 pt，宽高比 0.62–0.73），原图约 150 DPI；"
            "虽内嵌 44,662 字旧 OCR 文本层，但实测第 5/10/20 页均含双栏"
            "（如第 5 页左 35 / 右 51 块）且存在 'CSD-O2'、'M·小·希尔茨维娅'、"
            "'口静态图像' 等 OCR 错字，故统一渲染 300 DPI 单页 PNG 走视觉 OCR。"
        ),
        "inspection": {
            "pdf_path": str(pdf_path),
            "pdf_pages": page_count,
            "total_embedded_text_chars": total_chars,
            "zero_text_pages": zero_text_pages,
            "probe_pages": probe_pages,
        },
        "total_output_pages": len(pages_manifest),
        "blank_pages": [p["filename"] for p in pages_manifest if p["is_blank"]],
        "pages": pages_manifest,
    }
    (out_dir / "pages_manifest.json").write_text(
        json.dumps(manifest, ensure_ascii=False, indent=2),
        encoding="utf-8",
    )
    return manifest


def _prepare_cf2(
    scan_zip_path: Path,
    ocr_pdf_path: Path,
    out_dir: Path,
) -> dict[str, Any]:
    """比对设 2 PNG 原图与 OCR PDF，将 22 张跨页高清 PNG 沿精确中线裁切为 44 张单页 PNG。"""
    out_dir.mkdir(parents=True, exist_ok=True)
    doc_pdf = pymupdf.open(ocr_pdf_path)
    pdf_pages = len(doc_pdf)
    pdf_p1 = doc_pdf[0]
    pdf_p1_img = doc_pdf.extract_image(pdf_p1.get_images(full=True)[0][0])
    pdf_sample_dim = (pdf_p1_img["width"], pdf_p1_img["height"])
    doc_pdf.close()

    pages_manifest: list[dict[str, Any]] = []
    info_txt_content = ""
    raw_png_entries: list[str] = []

    out_idx = 0
    with zipfile.ZipFile(scan_zip_path) as zf:
        entries = sorted(zf.infolist(), key=lambda x: x.filename)
        for info in entries:
            if info.is_dir():
                continue
            if info.filename.lower().endswith(".txt"):
                info_txt_content = zf.read(info).decode("utf-8", errors="replace")[:600]
                continue
            if not info.filename.lower().endswith(".png"):
                continue

            raw_png_entries.append(info.filename)
            img = Image.open(io.BytesIO(zf.read(info))).convert("RGB")
            w, h = img.size
            mid_x = w // 2
            src_num = len(raw_png_entries)

            for side, box in (("left", (0, 0, mid_x, h)), ("right", (mid_x, 0, w, h))):
                out_idx += 1
                cropped = img.crop(box)
                mean_v, std_v, is_blank = _page_ink_stats(cropped)
                filename = f"cf2_p{out_idx:03d}.png"
                cropped.save(out_dir / filename, format="PNG")
                pages_manifest.append(
                    {
                        "page_no": out_idx,
                        "filename": filename,
                        "source_entry": info.filename,
                        "source_spread": src_num,
                        "side": side,
                        "width_px": cropped.size[0],
                        "height_px": cropped.size[1],
                        "gray_mean": mean_v,
                        "gray_std": std_v,
                        "is_cover": (src_num == 1 and side == "left")
                        or (src_num == 22 and side == "right"),
                        "is_blank": is_blank,
                    }
                )

    manifest = {
        "volume": "cf2",
        "title": "少女前线官方公式设定集 2 内部机密档案（中文无损原图裁切）",
        "source_selection_rationale": (
            "经对比，压缩包内 22 张 PNG（2_01 为 2576×2038，"
            "2_02–2_22 为 ~2930×2045，宽高比 1.26–1.45）为未经 PDF 二次压缩的原始双页"
            f"跨页无损扫描图（单半页 ~1465×2045 px）；而 {ocr_pdf_path.name}（{pdf_pages} 页，"
            f"首图 {pdf_sample_dim[0]}×{pdf_sample_dim[1]}）系由同一批扫描件切页后重压"
            "并嵌入有双栏串行错字文本层生成。"
            "因此优选 22 张无损跨页 PNG 按精确水平中线裁切为 44 张单页 PNG。"
        ),
        "inspection": {
            "scan_zip_path": str(scan_zip_path),
            "png_spread_count": len(raw_png_entries),
            "ocr_pdf_pages": pdf_pages,
            "info_txt_preview": info_txt_content,
        },
        "total_output_pages": len(pages_manifest),
        "blank_pages": [p["filename"] for p in pages_manifest if p["is_blank"]],
        "pages": pages_manifest,
    }
    (out_dir / "pages_manifest.json").write_text(
        json.dumps(manifest, ensure_ascii=False, indent=2),
        encoding="utf-8",
    )
    return manifest


def _prepare_cf3(
    pdf_path: Path,
    out_dir: Path,
    *,
    dpi: int = 300,
) -> dict[str, Any]:
    """将《机密文件 3》33 页横向双页 PDF 渲染并按精确中线裁切为 66 张单页 PNG。"""
    out_dir.mkdir(parents=True, exist_ok=True)
    doc = pymupdf.open(pdf_path)
    total_pages = len(doc)
    pages_manifest: list[dict[str, Any]] = []
    out_idx = 0

    for p_idx, page in enumerate(doc, 1):
        pix = page.get_pixmap(dpi=dpi, alpha=False)
        img = Image.frombytes("RGB", (pix.width, pix.height), pix.samples)
        w, h = img.size
        mid_x = w // 2

        for side, box in (("left", (0, 0, mid_x, h)), ("right", (mid_x, 0, w, h))):
            out_idx += 1
            cropped = img.crop(box)
            mean_v, std_v, is_blank = _page_ink_stats(cropped)
            filename = f"cf3_p{out_idx:03d}.png"
            cropped.save(out_dir / filename, format="PNG")
            pages_manifest.append(
                {
                    "page_no": out_idx,
                    "filename": filename,
                    "source_spread": p_idx,
                    "side": side,
                    "width_px": cropped.size[0],
                    "height_px": cropped.size[1],
                    "gray_mean": mean_v,
                    "gray_std": std_v,
                    "is_cover": (p_idx == 1 and side == "left")
                    or (p_idx == total_pages and side == "right"),
                    "is_blank": is_blank,
                }
            )

    doc.close()
    manifest = {
        "volume": "cf3",
        "title": "高清扫描-少前设3机密档案（33跨页切66单页）",
        "source_selection_rationale": (
            f"设 3 PDF 共 {total_pages} 页 841.89×595.28 pt 横向双页跨页纯图"
            "（嵌入图 4299×3035 px，0 字符文本层），"
            "统一按 300 DPI 渲染后沿精确水平中线裁切为 66 张单页 PNG，并自动标记纯白空白页。"
        ),
        "inspection": {
            "pdf_path": str(pdf_path),
            "pdf_spread_pages": total_pages,
        },
        "total_output_pages": len(pages_manifest),
        "blank_pages": [p["filename"] for p in pages_manifest if p["is_blank"]],
        "pages": pages_manifest,
    }
    (out_dir / "pages_manifest.json").write_text(
        json.dumps(manifest, ensure_ascii=False, indent=2),
        encoding="utf-8",
    )
    return manifest


def prepare_leak_maps(
    *,
    leaks_zip_path: Path,
    ledger_path: Path,
    out_dir: Path,
) -> dict[str, Any]:
    """依据 ledger.db media_assets 清单只读提取 53 张唯一泄露情报图并写 manifest。"""
    out_dir.mkdir(parents=True, exist_ok=True)
    uri = f"file:{ledger_path.resolve().as_posix()}?mode=ro"
    with sqlite3.connect(uri, uri=True) as conn:
        rows = conn.execute(
            """
            SELECT asset_id, relative_path, file_ext, sha256, size_bytes, paired_caption
            FROM media_assets
            WHERE work = 'leak'
            ORDER BY relative_path
            """
        ).fetchall()

    items: list[dict[str, Any]] = []
    with zipfile.ZipFile(leaks_zip_path) as zf:
        for idx, (asset_id, rel_path, file_ext, sha256, size_bytes, paired_caption) in enumerate(
            rows, 1
        ):
            raw = zf.read(rel_path)
            img = Image.open(io.BytesIO(raw))
            width, height = img.size
            fname = f"lm_{idx:03d}_{sha256[:8]}{file_ext}"
            (out_dir / fname).write_bytes(raw)
            items.append(
                {
                    "index": idx,
                    "asset_id": asset_id,
                    "filename": fname,
                    "original_name": Path(rel_path).name,
                    "relative_path": rel_path,
                    "sha256": sha256,
                    "size_bytes": size_bytes,
                    "width": width,
                    "height": height,
                    "paired_caption": paired_caption,
                }
            )

    manifest = {
        "total_images": len(items),
        "paired_captions_count": sum(1 for x in items if x.get("paired_caption")),
        "items": items,
    }
    (out_dir / "leak_maps_manifest.json").write_text(
        json.dumps(manifest, ensure_ascii=False, indent=2),
        encoding="utf-8",
    )
    return manifest


def prepare_all_cf_pages(
    *,
    config_path: Path,
    out_root: Path,
    dpi: int = 300,
    ledger_path: Path | None = None,
    only_leak_maps: bool = False,
) -> dict[str, Any]:
    """一次性准备 CF1/CF2/CF3 高清单页与泄露情报图导出清单。"""
    cfg = yaml.safe_load(config_path.read_text(encoding="utf-8"))
    sources = cfg["sources"]

    if only_leak_maps:
        if ledger_path is None:
            raise ValueError("启用 --only-leak-maps 时必须指定 --ledger 路径")
        lm = prepare_leak_maps(
            leaks_zip_path=Path(sources["leaks_zip"]),
            ledger_path=ledger_path,
            out_dir=out_root / "leak_maps",
        )
        return {"leak_maps": lm["total_images"], "paired_captions": lm["paired_captions_count"]}

    cf1_m = _prepare_cf1(Path(sources["artbook_v1_cn_scan_pdf"]), out_root / "cf1", dpi=dpi)
    cf2_m = _prepare_cf2(
        Path(sources["artbook_v2_cn_scan_zip"]),
        Path(sources["artbook_v2_cn_ocr_pdf"]),
        out_root / "cf2",
    )
    cf3_m = _prepare_cf3(Path(sources["artbook_v3_cn_scan_pdf"]), out_root / "cf3", dpi=dpi)

    summary: dict[str, Any] = {
        "cf1": {
            "pages": cf1_m["total_output_pages"],
            "blank_pages": cf1_m["blank_pages"],
            "inspection": cf1_m["inspection"],
            "rationale": cf1_m["source_selection_rationale"],
        },
        "cf2": {
            "pages": cf2_m["total_output_pages"],
            "blank_pages": cf2_m["blank_pages"],
            "inspection": cf2_m["inspection"],
            "rationale": cf2_m["source_selection_rationale"],
        },
        "cf3": {
            "pages": cf3_m["total_output_pages"],
            "blank_pages": cf3_m["blank_pages"],
            "inspection": cf3_m["inspection"],
            "rationale": cf3_m["source_selection_rationale"],
        },
        "total_pages": (
            cf1_m["total_output_pages"] + cf2_m["total_output_pages"] + cf3_m["total_output_pages"]
        ),
    }

    if ledger_path is not None and ledger_path.exists():
        lm = prepare_leak_maps(
            leaks_zip_path=Path(sources["leaks_zip"]),
            ledger_path=ledger_path,
            out_dir=out_root / "leak_maps",
        )
        summary["leak_maps"] = {
            "total_images": lm["total_images"],
            "paired_captions_count": lm["paired_captions_count"],
        }

    out_root.mkdir(parents=True, exist_ok=True)
    (out_root / "summary.json").write_text(
        json.dumps(summary, ensure_ascii=False, indent=2),
        encoding="utf-8",
    )
    return summary


def main() -> None:
    """命令行入口：切分设 1/2/3 高清单页并导出 53 张唯一泄露情报图。"""
    parser = argparse.ArgumentParser(description="准备 CF1/CF2/CF3 高清单页与泄露情报图包")
    parser.add_argument(
        "--config",
        type=Path,
        default=REPO_ROOT / "config" / "sources.local.yaml",
    )
    parser.add_argument(
        "--out",
        type=Path,
        default=REPO_ROOT / "data" / "intermediate" / "ocr_pages",
    )
    parser.add_argument(
        "--ledger",
        type=Path,
        default=REPO_ROOT / "data" / "ledger.db",
    )
    parser.add_argument("--dpi", type=int, default=300)
    parser.add_argument("--only-leak-maps", action="store_true")
    args = parser.parse_args()

    summary = prepare_all_cf_pages(
        config_path=args.config,
        out_root=args.out,
        dpi=args.dpi,
        ledger_path=args.ledger,
        only_leak_maps=args.only_leak_maps,
    )
    print(json.dumps(summary, ensure_ascii=False, indent=2))


if __name__ == "__main__":
    main()
