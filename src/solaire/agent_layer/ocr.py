"""Bounded, offline image text extraction shared by attachments and AI tools."""
from pathlib import Path
import os
import re
import subprocess
import tempfile

from PIL import Image, ImageOps
from solaire.web.extension_registry import resolve_exe

INSTALL_HINT = 'Ubuntu 请运行 scripts/install-ocr-ubuntu.sh；其他系统请在设置 → 扩展组件安装 OCR 及中文语言包。'
MAX_FILE_BYTES = 25 * 1024 * 1024


def use_ocr_worker() -> bool:
    return os.getenv("EH_OCR_WORKER") == "1"


def worker_text(content, lang: str = "chi_sim+eng") -> str:
    """Send only the image to the private Compose service; never follow redirects or proxies."""
    import httpx

    try:
        with httpx.Client(trust_env=False, timeout=httpx.Timeout(85, connect=3)) as client:
            response = client.post("http://ocr:8100/recognize", params={"lang": lang}, content=content)
    except httpx.HTTPError as exc:
        raise ValueError("OCR 服务暂时不可用，请稍后重试或改用人工核对。") from exc
    if response.status_code in (408, 413, 422, 429, 503):
        try:
            detail = response.json().get("detail")
        except (ValueError, AttributeError):
            detail = None
        if isinstance(detail, str):
            raise ValueError(detail)
    if response.status_code != 200:
        raise ValueError("OCR 处理失败，请检查服务状态。")
    return response.json()["text"]


def _prepare(image, target: Path, low_memory: bool):
    if image.width * image.height > 40_000_000:
        raise ValueError('OCR 图片不能超过 4000 万像素，请分割后上传')
    if not low_memory:
        ImageOps.exif_transpose(image).convert('RGB').save(target)
        return
    # Reduce JPEG resolution in the decoder, before allocating a full RGB frame.
    image.draft("L", (1600, 1600))
    if image.width * image.height > 16_000_000:
        raise ValueError("低内存 OCR 无法安全解码此图，请压缩到 1600 万像素内或分割。")
    image.thumbnail((2400, 2400), Image.Resampling.LANCZOS)
    upright = ImageOps.exif_transpose(image)
    if "A" in upright.getbands() or "transparency" in upright.info:
        rgba = upright.convert("RGBA")
        upright = Image.new("L", rgba.size, 255)
        upright.paste(rgba.convert("L"), mask=rgba.getchannel("A"))
    upright.convert("L").save(target, compress_level=1)


def extract_image_text(path: Path, *, lang: str = 'chi_sim+eng') -> str:
    if not re.fullmatch(r'[A-Za-z0-9_]+(?:\+[A-Za-z0-9_]+)*', lang):
        raise ValueError('OCR 语言参数无效')
    if path.stat().st_size > MAX_FILE_BYTES:
        raise ValueError('OCR 图片不能超过 25 MB')
    if use_ocr_worker():
        with path.open("rb") as source:
            return worker_text(source, lang)
    engine = resolve_exe('tesseract', 'tesseract')
    if not engine:
        raise FileNotFoundError(INSTALL_HINT)
    low_memory = os.getenv("EH_OCR_LOW_MEMORY") == "1"
    with tempfile.TemporaryDirectory(prefix='eh-ocr-') as directory:
        normalized = Path(directory) / 'image.png'
        with Image.open(path) as image:
            _prepare(image, normalized, low_memory)
        result = subprocess.run(
            [engine, str(normalized), 'stdout', '-l', lang],
            capture_output=True, text=True, encoding='utf-8', errors='replace', timeout=60,
            env={**os.environ, "OMP_THREAD_LIMIT": "1"} if low_memory else None,
        )
    if result.returncode:
        raise ValueError('OCR 执行失败，请检查图片及语言包。' + result.stderr[:300])
    text = result.stdout.strip()
    if not text:
        raise ValueError('未识别到文字，请上传清晰正向图片；手写、公式及图形请人工核对。')
    return text
