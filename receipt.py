#!/usr/bin/env python3
"""CLI for printing images and text notes to an Epson TM-T20II receipt printer."""

from __future__ import annotations

import argparse
import contextlib
import os
import random
import subprocess
import sys
import textwrap
from datetime import datetime
from pathlib import Path

import requests
from escpos import exceptions as escpos_exceptions
from escpos import printer
from PIL import Image, ImageOps

DEFAULT_PRINTER_IP = os.environ.get("RECEIPT_PRINTER_IP", "192.168.192.168")
DEFAULT_PRINTER_PORT = int(os.environ.get("RECEIPT_PRINTER_PORT", "9100"))
USB_VENDOR_ID = 0x04B8
USB_PRODUCT_ID = 0x0202
PRINT_WIDTH_PX = 576  # printable width of the TM-T20II at 203 dpi
TEXT_COLUMNS = 48  # font A columns on 80mm paper
HTTP_TIMEOUT = 15  # seconds
MAX_IMAGE_BYTES = 16 * 1024 * 1024  # cap on a single downloaded image

BASE_DIR = Path(__file__).resolve().parent
IMG_DIR = BASE_DIR / "img"
LEGACY_FULLWIDTH_DIR = BASE_DIR / "img_fullwidth"  # no longer written; removed by `clean`
CONNECT_SCRIPT = BASE_DIR / "connect_receipt.sh"

BANT_CATALOG_URL = "https://a.4cdn.org/bant/catalog.json"
BANT_IMAGE_URL = "https://i.4cdn.org/bant/{tim}{ext}"
PRINTABLE_EXTENSIONS = {".jpg", ".jpeg", ".png", ".webp", ".bmp"}


def setup_network(args: argparse.Namespace | None = None) -> None:
    """Bring up the printer's network interface via the connect script."""
    env = os.environ.copy()
    if args and not getattr(args, "usb", False):
        env["RECEIPT_PRINTER_IP"] = args.ip
        env["RECEIPT_PRINTER_PORT"] = str(args.port)
    subprocess.run(["bash", str(CONNECT_SCRIPT)], env=env, check=True)


def get_printer(args: argparse.Namespace) -> printer.Escpos:
    if args.usb:
        return printer.Usb(USB_VENDOR_ID, USB_PRODUCT_ID)
    return printer.Network(args.ip, port=args.port)


def prepare_for_print(img_path: Path) -> Image.Image:
    """Load an image resized to full printer width and dithered for thermal output.

    Transparency is composited onto white (thermal paper), then the image is
    autocontrast-stretched and Floyd-Steinberg dithered to 1-bit.
    """
    with Image.open(img_path) as img:
        if img.mode in ("RGBA", "LA") or (img.mode == "P" and "transparency" in img.info):
            rgba = img.convert("RGBA")
            background = Image.new("RGBA", rgba.size, "white")
            img = Image.alpha_composite(background, rgba)
        width, height = img.size
        new_height = round(PRINT_WIDTH_PX * height / width)
        resized = img.resize((PRINT_WIDTH_PX, new_height), Image.LANCZOS)
    return ImageOps.autocontrast(resized.convert("L")).convert("1")


def wrap_text(text: str) -> str:
    """Word-wrap text to the printer's column width, preserving blank lines."""
    lines = []
    for line in text.splitlines():
        lines.append(textwrap.fill(line, TEXT_COLUMNS) if line.strip() else "")
    return "\n".join(lines)


def _printable(thread: dict) -> bool:
    """True when the thread's OP image is safe to cache and print.

    Whitelist the extension (remote data, never trusted) and require a
    numeric tim so the filename can't escape IMG_DIR.
    """
    tim, ext = thread.get("tim"), thread.get("ext", "")
    return (
        isinstance(tim, int)
        and isinstance(ext, str)
        and ext.lower() in PRINTABLE_EXTENSIONS
    )


def download_random_bant_image() -> Path | None:
    """Download a random OP image from 4chan's /bant/ catalog.

    Reuses the local copy if the chosen image is already cached.
    """
    IMG_DIR.mkdir(exist_ok=True)

    response = requests.get(BANT_CATALOG_URL, timeout=HTTP_TIMEOUT)
    response.raise_for_status()
    catalog = response.json()

    threads = [thread for page in catalog for thread in page["threads"]]
    image_threads = [t for t in threads if _printable(t)]
    if not image_threads:
        return None

    thread = random.choice(image_threads)
    dest = IMG_DIR / f"{thread['tim']}{thread['ext'].lower()}"
    if dest.is_file():
        return dest

    image_url = BANT_IMAGE_URL.format(tim=thread["tim"], ext=thread["ext"])
    img_response = requests.get(image_url, timeout=HTTP_TIMEOUT)
    img_response.raise_for_status()
    data = img_response.content
    if len(data) > MAX_IMAGE_BYTES:
        print(
            f"Skipping {dest.name}: {len(data) // 1024} KB exceeds the "
            f"{MAX_IMAGE_BYTES // 1024} KB cap.",
            file=sys.stderr,
        )
        return None
    dest.write_bytes(data)

    return dest


def cached_images() -> list[Path]:
    """Cached images, newest first."""
    if not IMG_DIR.is_dir():
        return []
    return sorted(
        (f for f in IMG_DIR.iterdir() if f.is_file()),
        key=lambda f: f.stat().st_mtime,
        reverse=True,
    )


def print_image(p: printer.Escpos, img_path: Path, args: argparse.Namespace) -> printer.Escpos:
    """Print an image, reconnecting and retrying once if the printer drops.

    Returns the (possibly reconnected) printer so the caller keeps a live handle.
    """
    prepared = prepare_for_print(img_path)
    try:
        p.image(prepared, impl="bitImageColumn")
    except (OSError, escpos_exceptions.Error) as e:
        print(f"Print failed ({e}); reconnecting...", file=sys.stderr)
        if not args.usb:
            setup_network(args)
        p = get_printer(args)
        p.image(prepared, impl="bitImageColumn")
    return p


def cmd_image(p: printer.Escpos, args: argparse.Namespace) -> int:
    for _ in range(args.count):
        img = download_random_bant_image()
        if img is None:
            print("No images found on /bant/.", file=sys.stderr)
            return 1
        p.textln(img.stem)
        p = print_image(p, img, args)
        p.cut()
    return 0


def cmd_note(p: printer.Escpos, args: argparse.Namespace) -> int:
    text = args.text
    if text is None or text == "-":
        text = sys.stdin.read().rstrip("\n")
    if not text:
        print("Nothing to print.", file=sys.stderr)
        return 1
    if args.timestamp:
        p.textln(datetime.now().strftime("%Y-%m-%d %H:%M"))
        p.textln("-" * TEXT_COLUMNS)
    p.textln(wrap_text(text))
    p.cut()
    return 0


def cmd_print(p: printer.Escpos, args: argparse.Namespace) -> int:
    if not args.path.is_file():
        print(f"File not found: {args.path}", file=sys.stderr)
        return 1
    if args.message:
        p.textln(wrap_text(args.message))
    p = print_image(p, args.path, args)
    p.cut()
    return 0


def cmd_qr(p: printer.Escpos, args: argparse.Namespace) -> int:
    if args.message:
        p.textln(wrap_text(args.message))
    # Size 8 is the largest module size that reliably fits 576px with quiet zones.
    p.qr(args.content, size=8, center=True)
    p.cut()
    return 0


def cmd_reprint(p: printer.Escpos, args: argparse.Namespace) -> int:
    images = cached_images()
    if not images:
        print("Image cache is empty.", file=sys.stderr)
        return 1
    if args.name:
        matches = [f for f in images if f.name == args.name or f.stem == args.name]
        if not matches:
            print(f"No cached image named {args.name!r}. Try './receipt.py list'.", file=sys.stderr)
            return 1
        target = matches[0]
    else:
        target = images[0]
    p.textln(target.stem)
    p = print_image(p, target, args)
    p.cut()
    return 0


def cmd_status(args: argparse.Namespace) -> int:
    try:
        if not args.usb:
            setup_network(args)
        p = get_printer(args)
        p.close()
    except Exception as e:
        print(f"Printer unreachable: {e}", file=sys.stderr)
        return 1
    target = "USB" if args.usb else f"{args.ip}:{args.port}"
    print(f"Printer reachable ({target}).")
    return 0


def cmd_list() -> int:
    images = cached_images()
    if not images:
        print("Image cache is empty.")
        return 0
    total_bytes = 0
    for f in images:
        size = f.stat().st_size
        total_bytes += size
        print(f"{f.name}  ({size // 1024} KB)")
    print(f"\n{len(images)} image(s), {total_bytes / 1024 / 1024:.1f} MB total")
    return 0


def cmd_clean(yes: bool = False) -> int:
    """Remove cached images and the legacy full-width directory.

    Unlinks files instead of rmtree so a stray file outside the cache
    can never be deleted; the dirs are left in place.
    """
    images = cached_images()
    legacy_files = (
        list(LEGACY_FULLWIDTH_DIR.iterdir()) if LEGACY_FULLWIDTH_DIR.is_dir() else []
    )
    if not images and not legacy_files:
        print("Nothing to clean.")
        return 0
    if not yes:
        reply = input(
            f"Delete {len(images) + len(legacy_files)} cached image(s)? [y/N] "
        )
        if reply.strip().lower() not in ("y", "yes"):
            print("Aborted.")
            return 1
    for f in images:
        f.unlink()
    for f in legacy_files:
        f.unlink()
    print(f"Removed {len(images) + len(legacy_files)} cached image(s).")
    return 0


def positive_int(value: str) -> int:
    n = int(value)
    if n < 1:
        raise argparse.ArgumentTypeError("count must be at least 1")
    return n


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="Receipt printer CLI")
    parser.add_argument(
        "--usb",
        action="store_true",
        help="Connect over USB instead of Ethernet (skips network setup)",
    )
    parser.add_argument(
        "--ip",
        default=DEFAULT_PRINTER_IP,
        help=f"Printer IP address (default: {DEFAULT_PRINTER_IP}, env RECEIPT_PRINTER_IP)",
    )
    parser.add_argument(
        "--port",
        type=int,
        default=DEFAULT_PRINTER_PORT,
        help=f"Printer port (default: {DEFAULT_PRINTER_PORT}, env RECEIPT_PRINTER_PORT)",
    )
    subparsers = parser.add_subparsers(dest="command", required=True)

    image_p = subparsers.add_parser("image", help="Print random /bant/ images")
    image_p.add_argument(
        "count",
        nargs="?",
        type=positive_int,
        default=1,
        help="Number of images to print (default: 1)",
    )

    note_p = subparsers.add_parser("note", help="Print a text note")
    note_p.add_argument(
        "text",
        nargs="?",
        default=None,
        help="The note to print ('-' or omitted to read from stdin)",
    )
    note_p.add_argument(
        "-t",
        "--timestamp",
        action="store_true",
        help="Print a date/time header above the note",
    )

    print_p = subparsers.add_parser("print", help="Print a local image")
    print_p.add_argument("path", type=Path, help="Path to the image file")
    print_p.add_argument("message", nargs="?", default=None, help="Optional caption")

    qr_p = subparsers.add_parser("qr", help="Print a QR code")
    qr_p.add_argument("content", help="Text or URL to encode")
    qr_p.add_argument("message", nargs="?", default=None, help="Optional caption")

    reprint_p = subparsers.add_parser("reprint", help="Reprint a cached image")
    reprint_p.add_argument(
        "name",
        nargs="?",
        default=None,
        help="Cached image filename or stem (default: most recent)",
    )

    subparsers.add_parser("status", help="Check whether the printer is reachable")
    subparsers.add_parser("list", help="List the downloaded image cache")
    clean_p = subparsers.add_parser("clean", help="Delete the downloaded image cache")
    clean_p.add_argument(
        "-y", "--yes", action="store_true", help="Skip the confirmation prompt"
    )
    subparsers.add_parser("tui", help="Open the interactive terminal UI")

    return parser


def main() -> int:
    args = build_parser().parse_args()

    if args.command == "tui":
        try:
            from receipt_tui import run_tui
        except ModuleNotFoundError as e:
            print(
                f"The TUI needs the 'textual' package ({e}). "
                "Install it with: pip install 'receipt-maker[tui]' or pip install textual",
                file=sys.stderr,
            )
            return 1
        return run_tui(args)
    if args.command == "list":
        return cmd_list()
    if args.command == "clean":
        return cmd_clean(args.yes)
    if args.command == "status":
        return cmd_status(args)

    try:
        if not args.usb:
            setup_network(args)
        p = get_printer(args)
    except Exception as e:
        print(f"Could not connect to printer: {e}", file=sys.stderr)
        return 1

    commands = {
        "image": cmd_image,
        "note": cmd_note,
        "print": cmd_print,
        "qr": cmd_qr,
        "reprint": cmd_reprint,
    }
    try:
        with contextlib.closing(p):
            return commands[args.command](p, args)
    except requests.RequestException as e:
        print(f"Download failed: {e}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    sys.exit(main())
