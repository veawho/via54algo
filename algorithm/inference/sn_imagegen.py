#!/usr/bin/env python3
"""SenseNova image generation (sensenova-u1-fast) — shared by the algorithm
Telegram bot and the sn-img CLI.

Endpoint: POST https://token.sensenova.cn/v1/images/generations
Auth:     Authorization: Bearer $SENSENOVA_API_KEY
Notes:    returned URLs are TEMPORARY (valid ~1h) — we download immediately.
          size must be one of the platform's fixed aspect-ratio constants.
"""
import json
import os
import time
import urllib.request
import urllib.error
from pathlib import Path

BASE_URL = "https://token.sensenova.cn/v1"
MODEL = "sensenova-u1-fast"

VALID_SIZES = {
    "1664x2496", "2496x1664", "1760x2368", "2368x1760",
    "1824x2272", "2272x1824", "2048x2048", "2752x1536",
    "1536x2752", "3072x1376", "1344x3136", "2560x720", "3072x864",
}
DEFAULT_SIZE = "2048x2048"
DEFAULT_OUT_DIR = "/root/data/img"


class ImageGenError(Exception):
    pass


def _get_key() -> str:
    key = os.environ.get("SENSENOVA_API_KEY", "").strip()
    if not key:
        raise ImageGenError(
            "SENSENOVA_API_KEY not set (add it to the bot's EnvironmentFile "
            "or export it in your shell)"
        )
    return key


def generate_image(prompt: str, size: str = DEFAULT_SIZE,
                   out_dir: str = DEFAULT_OUT_DIR) -> dict:
    """Generate an image with sensenova-u1-fast and download it locally.

    Returns {"path": str, "url": str, "size": str}.
    """
    if size not in VALID_SIZES:
        raise ImageGenError(
            "invalid size {!r}; must be one of: {}".format(
                size, ", ".join(sorted(VALID_SIZES)))
        )
    if not prompt or not prompt.strip():
        raise ImageGenError("empty prompt")

    key = _get_key()
    body = json.dumps({
        "model": MODEL,
        "prompt": prompt.strip(),
        "size": size,
        "n": 1,
    }).encode()

    req = urllib.request.Request(
        "{}/images/generations".format(BASE_URL),
        data=body,
        headers={
            "Authorization": "Bearer {}".format(key),
            "Content-Type": "application/json",
        },
        method="POST",
    )
    try:
        with urllib.request.urlopen(req, timeout=120) as resp:
            data = json.loads(resp.read().decode())
    except urllib.error.HTTPError as e:
        detail = ""
        try:
            detail = e.read().decode()[:300]
        except Exception:
            pass
        raise ImageGenError("HTTP {}: {}".format(e.code, detail))
    except urllib.error.URLError as e:
        raise ImageGenError("network error: {}".format(e.reason))

    items = data.get("data") or []
    if not items:
        raise ImageGenError("no image in response: {}".format(str(data)[:200]))
    url = items[0].get("url") or items[0].get("b64_json")
    if not url:
        raise ImageGenError("no url in response item: {}".format(str(items[0])[:200]))

    # Download immediately (URL expires in ~1h).
    out = Path(out_dir)
    out.mkdir(parents=True, exist_ok=True)
    dest = out / "sn_{}.png".format(int(time.time()))
    try:
        urllib.request.urlretrieve(url, dest)
    except Exception as e:
        raise ImageGenError("download failed: {} (url was {}...)".format(e, url[:80]))

    return {"path": str(dest), "url": url, "size": size}


if __name__ == "__main__":
    import argparse
    import sys

    parser = argparse.ArgumentParser(description="SenseNova u1-fast image generation")
    parser.add_argument("prompt", nargs="+", help="image description")
    parser.add_argument("--size", default=DEFAULT_SIZE, help="e.g. 2048x2048, 2752x1536 (16:9)")
    parser.add_argument("--out", default=DEFAULT_OUT_DIR, help="output directory")
    parser.add_argument("--open", action="store_true", help="open with xdg-open")
    args = parser.parse_args()

    try:
        result = generate_image(" ".join(args.prompt), args.size, args.out)
    except ImageGenError as e:
        print("error: {}".format(e), file=sys.stderr)
        sys.exit(1)

    print("image: {}".format(result["path"]))
    print("size:  {}".format(result["size"]))
    print("url:   {}".format(result["url"]))
    if args.open:
        os.system("xdg-open {} >/dev/null 2>&1 &".format(result["path"]))
