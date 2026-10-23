#!/usr/bin/env python3
"""CLI for printing images and text notes to an Epson TM-T20II receipt printer."""

from __future__ import annotations

import argparse
import contextlib
import io
import ipaddress
import os
import random
import subprocess
import sys
import textwrap
from datetime import datetime
from pathlib import Path
from typing import BinaryIO

import requests
from escpos import exceptions as escpos_exceptions
from escpos import printer
from PIL import Image, ImageOps

FALLBACK_PRINTER_IP = "192.168.192.168"


def _env_ip() -> str:
    raw = os.environ.get("RECEIPT_PRINTER_IP", FALLBACK_PRINTER_IP).strip()
    try:
        ipaddress.ip_address(raw)
    except ValueError:
        print(f"Ignoring invalid RECEIPT_PRINTER_IP={raw!r}.", file=sys.stderr)
        return FALLBACK_PRINTER_IP
    return raw


def _env_port() -> int:
    raw = os.environ.get("RECEIPT_PRINTER_PORT", "9100")
    try:
        return int(raw)
    except ValueError:
        print(f"Ignoring invalid RECEIPT_PRINTER_PORT={raw!r}; using 9100.", file=sys.stderr)
        return 9100


DEFAULT_PRINTER_IP = _env_ip()
DEFAULT_PRINTER_PORT = _env_port()
USB_VENDOR_ID = 0x04B8
USB_PRODUCT_ID = 0x0202
PRINT_WIDTH_PX = 576  # printable width of the TM-T20II at 203 dpi
TEXT_COLUMNS = 48  # font A columns on 80mm paper
TEXT_SIZES = (1, 2, 3)  # note character magnifications; columns shrink to match
HTTP_TIMEOUT = 15  # seconds
MAX_IMAGE_BYTES = 16 * 1024 * 1024  # cap on a single downloaded or uploaded image
DEFAULT_WEB_LISTEN = "100.107.152.119:8765"  # stppi's Tailscale IP; nginx on stpvm proxies here

BASE_DIR = Path(__file__).resolve().parent
IMG_DIR = BASE_DIR / "img"
LEGACY_FULLWIDTH_DIR = BASE_DIR / "img_fullwidth"  # no longer written; removed by `clean`
CONNECT_SCRIPT = BASE_DIR / "connect_receipt.sh"

BANT_CATALOG_URL = "https://a.4cdn.org/bant/catalog.json"
BANT_IMAGE_URL = "https://i.4cdn.org/bant/{tim}{ext}"
PRINTABLE_EXTENSIONS = {".jpg", ".jpeg", ".png", ".webp", ".bmp"}

# Untrusted 4chan bytes: refuse absurd pixel counts (decode bomb) before Image.open.
Image.MAX_IMAGE_PIXELS = 32_000_000


def setup_network(args: argparse.Namespace | None = None) -> None:
    """Bring up the printer's network interface via the connect script."""
    env = os.environ.copy()
    if args and not getattr(args, "usb", False):
        env["RECEIPT_PRINTER_IP"] = args.ip
        env["RECEIPT_PRINTER_PORT"] = str(args.port)
    subprocess.run(["bash", str(CONNECT_SCRIPT)], env=env, check=True)  # noqa: S603, S607


def setup_network_quiet(args: argparse.Namespace) -> None:
    """Run the connect script with output captured, so callers can redirect it (TUI, web)."""
    env = os.environ.copy()
    env["RECEIPT_PRINTER_IP"] = args.ip
    env["RECEIPT_PRINTER_PORT"] = str(args.port)
    bash_path = str(CONNECT_SCRIPT)  # noqa: S607 - fixed project script
    result = subprocess.run(  # noqa: S603
        ["/bin/bash", bash_path],
        env=env,
        capture_output=True,
        text=True,
        stdin=subprocess.DEVNULL,
        timeout=60,
    )
    if result.stdout:
        print(result.stdout, end="")
    if result.stderr:
        print(result.stderr, end="")
    if result.returncode != 0:
        raise RuntimeError(f"connect script failed (exit {result.returncode})")


def needs_setup(args: argparse.Namespace) -> bool:
    """Ethernet needs the connect script, unless --no-setup says the link is already up."""
    return not args.usb and not getattr(args, "no_setup", False)


def get_printer(args: argparse.Namespace) -> printer.Escpos:
    if args.usb:
        return printer.Usb(USB_VENDOR_ID, USB_PRODUCT_ID)
    return printer.Network(args.ip, port=args.port)


def prepare_for_print(img_path: Path | BinaryIO) -> Image.Image:
    """Load an image resized to full printer width and dithered for thermal output.

    Transparency is composited onto white (thermal paper), then the image is
    autocontrast-stretched and Floyd-Steinberg dithered to 1-bit.
    """
    with Image.open(img_path) as img:
        img.load()  # DecompressionBombError and truncated files surface here, inside `with`
        if img.mode in ("RGBA", "LA") or (img.mode == "P" and "transparency" in img.info):
            rgba = img.convert("RGBA")
            background = Image.new("RGBA", rgba.size, "white")
            img = Image.alpha_composite(background, rgba)
        width, height = img.size
        new_height = max(1, round(PRINT_WIDTH_PX * height / width))
        resized = img.resize((PRINT_WIDTH_PX, new_height), Image.LANCZOS)
    return ImageOps.autocontrast(resized.convert("L")).convert("1")


def wrap_text(text: str, columns: int = TEXT_COLUMNS) -> str:
    """Word-wrap text to the printer's column width, preserving blank lines."""
    lines = []
    for line in text.splitlines():
        lines.append(textwrap.fill(line, columns) if line.strip() else "")
    return "\n".join(lines)


def _printable(thread: dict) -> bool:
    """True when the thread's OP image is safe to cache and print.

    Whitelist the extension (remote data, never trusted) and require a
    positive integer tim so the filename can't escape IMG_DIR.
    """
    tim, ext = thread.get("tim"), thread.get("ext", "")
    return (
        isinstance(tim, int)
        and tim > 0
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

    # noqa: S311 — random pick is a convenience choice among catalog entries, not a security decision
    thread = random.choice(image_threads)  # noqa: S311 - non-security choice
    ext = thread["ext"].lower()
    dest = IMG_DIR / f"{thread['tim']}{ext}"
    if dest.is_file():
        return dest

    image_url = BANT_IMAGE_URL.format(tim=thread["tim"], ext=ext)
    # Stream the body: the cap must fire before a huge response is fully in memory.
    with requests.get(image_url, timeout=HTTP_TIMEOUT, stream=True) as img_response:
        img_response.raise_for_status()
        buf = io.BytesIO()
        size = 0
        oversize = False
        for chunk in img_response.iter_content(64 * 1024):
            size += len(chunk)
            if size > MAX_IMAGE_BYTES:
                oversize = True
                break
            buf.write(chunk)
    if oversize:
        print(
            f"Skipping {dest.name}: exceeds the {MAX_IMAGE_BYTES // 1024} KB cap.",
            file=sys.stderr,
        )
        return None
    dest.write_bytes(buf.getvalue())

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


def close_quietly(p: printer.Escpos) -> None:
    """Close a printer handle, ignoring errors from an already-dead socket."""
    with contextlib.suppress(Exception):
        p.close()


def print_image(
    p: printer.Escpos, img_path: Path | BinaryIO, args: argparse.Namespace
) -> printer.Escpos:
    """Print an image, reconnecting and retrying once if the printer drops.

    Returns the (possibly reconnected) printer so the caller keeps a live handle.
    """
    prepared = prepare_for_print(img_path)
    try:
        p.image(prepared, impl="bitImageColumn")
    except (OSError, escpos_exceptions.Error) as e:
        print(f"Print failed ({e}); reconnecting...", file=sys.stderr)
        close_quietly(p)
        if needs_setup(args):
            setup_network(args)
        p = get_printer(args)
        # Record it so main() closes the live handle, not the one it opened.
        args._printer = p
        p.image(prepared, impl="bitImageColumn")
    return p


def cmd_image(p: printer.Escpos, args: argparse.Namespace) -> int:
    printed = 0
    for _ in range(args.count):
        img = download_random_bant_image()
        if img is None:
            # Keep going: one skipped image shouldn't discard the rest of the run.
            print("No printable image found; skipping.", file=sys.stderr)
            continue
        p.textln(img.stem)
        p = print_image(p, img, args)
        p.cut()
        printed += 1
    if printed == 0:
        print("No images printed.", file=sys.stderr)
        return 1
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
    size = getattr(args, "size", 1)
    if size > 1:
        p.set(custom_size=True, width=size, height=size)
    p.textln(wrap_text(text, TEXT_COLUMNS // size))
    if size > 1:
        p.set(normal_textsize=True)  # the mode outlives this connection
    p.cut()
    return 0


def cmd_print(p: printer.Escpos, args: argparse.Namespace) -> int:
    # `data` is an in-memory upload (web server); it is never written to disk.
    data = getattr(args, "data", None)
    if data is not None:
        source: Path | BinaryIO = io.BytesIO(data)
    elif args.path.is_file():
        source = args.path
    else:
        print(f"File not found: {args.path}", file=sys.stderr)
        return 1
    if args.message:
        p.textln(wrap_text(args.message))
    p = print_image(p, source, args)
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
        if needs_setup(args):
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
        [f for f in LEGACY_FULLWIDTH_DIR.iterdir() if f.is_file()]
        if LEGACY_FULLWIDTH_DIR.is_dir()
        else []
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


def run_action(command: str, base: argparse.Namespace, **params) -> tuple[int, str]:
    """Run a command handler, capturing its terminal output (used by the TUI and web server).

    Mirrors main(): every action connects fresh, so a dropped printer never
    leaves the caller holding a dead handle. redirect_stdout is process-global,
    so concurrent callers must serialize.
    """
    args = argparse.Namespace(**{**vars(base), **params, "command": command})
    buf = io.StringIO()
    with contextlib.redirect_stdout(buf), contextlib.redirect_stderr(buf):
        try:
            rc = _dispatch(command, args)
        except Exception as e:
            print(f"Error: {e}")
            rc = 1
    return rc, buf.getvalue().rstrip()


def _dispatch(command: str, args: argparse.Namespace) -> int:
    if command == "list":
        return cmd_list()
    # No TTY to prompt on: the button press is the confirmation.
    if command == "clean":
        return cmd_clean(yes=True)
    if command == "status":
        if needs_setup(args):
            setup_network_quiet(args)
            # Already up; cmd_status must not rerun the script with uncaptured output.
            args = argparse.Namespace(**{**vars(args), "no_setup": True})
        return cmd_status(args)
    if needs_setup(args):
        setup_network_quiet(args)
    handlers = {
        "image": cmd_image,
        "note": cmd_note,
        "print": cmd_print,
        "qr": cmd_qr,
        "reprint": cmd_reprint,
    }
    p = get_printer(args)
    # print_image() may reconnect and stash the new handle here; close whichever is live.
    args._printer = p
    try:
        return handlers[command](p, args)
    finally:
        close_quietly(args._printer)


def _valid_ip(value: str) -> str:
    # The IP is interpolated into the connect script's environment; reject shell metacharacters.
    try:
        ipaddress.ip_address(value.strip())
    except ValueError:
        raise argparse.ArgumentTypeError(f"not a valid IP address: {value!r}") from None
    return value.strip()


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
        type=_valid_ip,
        default=DEFAULT_PRINTER_IP,
        help=f"Printer IP address (default: {DEFAULT_PRINTER_IP}, env RECEIPT_PRINTER_IP)",
    )
    parser.add_argument(
        "--port",
        type=int,
        default=DEFAULT_PRINTER_PORT,
        help=f"Printer port (default: {DEFAULT_PRINTER_PORT}, env RECEIPT_PRINTER_PORT)",
    )
    parser.add_argument(
        "--no-setup",
        action="store_true",
        help="Don't run the connect script (the printer link is already configured)",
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
    note_p.add_argument(
        "-s",
        "--size",
        type=int,
        choices=TEXT_SIZES,
        default=1,
        help="Text magnification (default: 1, 48 columns; 2 is 24, 3 is 16)",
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
    serve_p = subparsers.add_parser("serve", help="Run the web server for printing from the site")
    serve_p.add_argument(
        "--listen",
        default=os.environ.get("RECEIPT_WEB_LISTEN", DEFAULT_WEB_LISTEN),
        help=f"host:port to bind (default: {DEFAULT_WEB_LISTEN}, env RECEIPT_WEB_LISTEN)",
    )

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
    if args.command == "serve":
        try:
            from receipt_web import serve
        except ModuleNotFoundError as e:
            print(
                f"The web server needs extra packages ({e}). "
                "Install them with: pip install 'receipt-maker[web]'",
                file=sys.stderr,
            )
            return 1
        return serve(args)
    if args.command == "list":
        return cmd_list()
    if args.command == "clean":
        return cmd_clean(args.yes)
    if args.command == "status":
        return cmd_status(args)

    try:
        if needs_setup(args):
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
    # print_image() may reconnect and stash the new handle on args; close whichever is live.
    args._printer = p
    try:
        return commands[args.command](p, args)
    except requests.RequestException as e:
        print(f"Download failed: {e}", file=sys.stderr)
        return 1
    except KeyboardInterrupt:
        print("Aborted.", file=sys.stderr)
        return 130
    except (OSError, escpos_exceptions.Error, Image.UnidentifiedImageError) as e:
        print(f"Print failed: {e}", file=sys.stderr)
        return 1
    finally:
        close_quietly(args._printer)


if __name__ == "__main__":
    sys.exit(main())
