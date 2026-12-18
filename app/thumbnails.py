"""模型图片缩略图：落盘缓存 + Pillow 可选依赖，缺失/失败时回退原图。

缓存键包含源文件路径、mtime_ns、大小与目标宽度，源图被替换后自动失效
（生成新文件，旧缓存文件保留不删，避免误删用户数据；体积很小）。
生成过程全局串行，避免 NAS 上多张大图同时解码抢 CPU/内存。
"""

import hashlib
import threading
from pathlib import Path
from typing import Optional

IMAGE_EXTENSIONS = {".jpg", ".jpeg", ".png", ".webp", ".gif", ".bmp", ".avif"}

_GENERATE_LOCK = threading.Lock()


def _load_pillow():
    try:
        from PIL import Image, ImageOps
    except Exception:
        return None, None
    return Image, ImageOps


def thumbnail_cache_path(src: Path, cache_root: Path, width: int) -> Path:
    stat = src.stat()
    key_src = f"{src.resolve()}|{stat.st_mtime_ns}|{stat.st_size}|w{int(width)}"
    digest = hashlib.sha256(key_src.encode("utf-8")).hexdigest()[:32]
    return Path(cache_root) / digest[:2] / f"{digest}.jpg"


def get_or_create_thumbnail(src: Path, cache_root: Path, width: int) -> Optional[Path]:
    """返回缩略图路径；Pillow 不可用/源图不大于目标宽度/生成失败时返回 None（调用方回退原图）。"""
    src = Path(src)
    width = max(40, min(int(width or 480), 2000))
    if src.suffix.lower() not in IMAGE_EXTENSIONS or not src.is_file():
        return None
    try:
        target = thumbnail_cache_path(src, cache_root, width)
    except Exception:
        return None
    if target.is_file() and target.stat().st_size > 0:
        return target

    Image, ImageOps = _load_pillow()
    if Image is None:
        return None

    with _GENERATE_LOCK:
        if target.is_file() and target.stat().st_size > 0:
            return target
        try:
            with Image.open(src) as img:
                img = ImageOps.exif_transpose(img)
                if img.width <= width:
                    return None
                ratio = width / float(img.width)
                height = max(1, round(img.height * ratio))
                img = img.resize((width, height), Image.LANCZOS)
                if img.mode in ("RGBA", "LA", "P"):
                    img = img.convert("RGBA")
                    background = Image.new("RGB", img.size, (255, 255, 255))
                    background.paste(img, mask=img.split()[-1])
                    img = background
                elif img.mode != "RGB":
                    img = img.convert("RGB")
                target.parent.mkdir(parents=True, exist_ok=True)
                tmp = target.with_suffix(".tmp.jpg")
                img.save(tmp, "JPEG", quality=80, optimize=True)
                tmp.replace(target)
            return target
        except Exception:
            return None
