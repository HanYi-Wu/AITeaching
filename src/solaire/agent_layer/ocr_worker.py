"""Single-process OCR endpoint on an internal network, with no project or DB mount."""
import asyncio
import subprocess
import tempfile
from pathlib import Path
from shutil import which

from fastapi import FastAPI, HTTPException, Request
from fastapi.concurrency import run_in_threadpool
from PIL import Image

from .ocr import MAX_FILE_BYTES, extract_image_text, use_ocr_worker

app = FastAPI(docs_url=None, redoc_url=None, openapi_url=None)
_page = asyncio.Semaphore(1)
_waiting = 0


@app.get("/health")
async def health():
    if not which("tesseract") or use_ocr_worker():
        raise HTTPException(503, "OCR 引擎不可用")
    return {"ready": True, "busy": _page.locked(), "waiting": _waiting}


@app.post("/recognize")
async def recognize(request: Request, lang: str = "chi_sim+eng"):
    global _waiting
    if use_ocr_worker():
        raise HTTPException(503, "OCR 服务配置循环")
    if lang not in {"chi_sim+eng", "chi_sim", "eng", "eng+chi_sim"}:
        raise HTTPException(422, "OCR 容器仅安装中文简体和英文语言包。")
    # One running, one waiting. Do not collect an unbounded backlog of large bodies.
    if _waiting:
        raise HTTPException(429, "OCR 正忙，请稍后重试。", headers={"Retry-After": "10"})
    _waiting += 1
    try:
        await asyncio.wait_for(_page.acquire(), timeout=10)
    except TimeoutError:
        raise HTTPException(429, "OCR 正忙，请稍后重试。") from None
    finally:
        _waiting -= 1
    try:
        with tempfile.TemporaryDirectory(prefix="page-") as directory:
            image = Path(directory) / "upload"
            async with asyncio.timeout(12):
                with image.open("wb") as dest:
                    async for chunk in request.stream():
                        if dest.tell() + len(chunk) > MAX_FILE_BYTES:
                            raise HTTPException(413, "单张图片不得超过 25 MB")
                        dest.write(chunk)
            return {"text": await run_in_threadpool(extract_image_text, image, lang=lang)}
    except ValueError as exc:
        raise HTTPException(422, str(exc)) from exc
    except FileNotFoundError as exc:
        raise HTTPException(503, "OCR 引擎不可用，请检查服务安装。") from exc
    except TimeoutError as exc:
        raise HTTPException(408, "图片上传超时，请检查网络后重试。") from exc
    except subprocess.TimeoutExpired as exc:
        raise HTTPException(422, "图片识别超时，请分割图片后重试。") from exc
    except (OSError, Image.DecompressionBombError) as exc:
        raise HTTPException(422, "图片解码失败，请检查格式或分割图片。") from exc
    finally:
        _page.release()
