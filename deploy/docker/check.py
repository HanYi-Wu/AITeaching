"""Run inside the API container via docker compose exec -T api python - < deploy/docker/check.py."""
import argparse
from io import BytesIO
import re

import httpx
from PIL import Image, ImageDraw, ImageFont

from solaire.agent_layer.ocr import worker_text
from solaire.web.papers import presence_store


def verify_web(client, require_admin):
    home = client.get("/").raise_for_status()
    if client.get("/student").content != home.content:
        raise RuntimeError("SPA route unavailable")
    assets = set(re.findall(r"/assets/[\w.-]+", home.text))
    if not assets:
        raise RuntimeError("No versioned assets found")
    for path in assets:
        asset = client.get(path).raise_for_status()
        if "immutable" not in asset.headers.get("cache-control", ""):
            raise RuntimeError(f"Asset missing immutable cache policy: {path}")
    if client.get("/api/health").raise_for_status().json()["status"] != "ok":
        raise RuntimeError("API not ready")
    if client.get("/api/student/papers").status_code != 401:
        raise RuntimeError("Anonymous request was not rejected as expected")
    status = client.get("/api/platform/status").raise_for_status().json()
    if not (status["public_mode"] and status["project_bound"]):
        raise RuntimeError("Incorrect access mode or workspace")
    if require_admin and not status["admin_exists"]:
        raise RuntimeError("Create an administrator through a local tunnel before opening LAN access")
    print(f"Web/API OK ({len(assets)} assets); admin initialized: {status['admin_exists']}")


def verify_modules():
    if presence_store.enabled():
        if presence_store.latest(["deployment-read-only-check"]) is None:
            raise RuntimeError("MySQL presence unavailable")
        print("MySQL presence read OK")
    raw = BytesIO()
    with Image.new("RGB", (900, 240), "white") as image:
        font = ImageFont.load_default(size=76)
        ImageDraw.Draw(image).text((35, 65), "OriginReach 12345", font=font, fill="black")
        image.save(raw, "PNG")
    if "12345" not in worker_text(raw.getvalue(), "eng"):
        raise RuntimeError("OCR cannot recognize the printed sample")
    print("OCR OK")


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("--before-bootstrap", action="store_true")
    args = parser.parse_args()
    with httpx.Client(base_url="http://web:8080", trust_env=False, timeout=10) as client:
        verify_web(client, not args.before_bootstrap)
    verify_modules()
