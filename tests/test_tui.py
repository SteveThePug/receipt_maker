import argparse

import pytest

import receipt

receipt_tui = pytest.importorskip("receipt_tui")


def make_base_args(**overrides):
    defaults = {
        "usb": True,  # avoids the network setup script in tests
        "ip": receipt.DEFAULT_PRINTER_IP,
        "port": receipt.DEFAULT_PRINTER_PORT,
        "command": "tui",
    }
    defaults.update(overrides)
    return argparse.Namespace(**defaults)


def test_parser_accepts_tui():
    assert receipt.build_parser().parse_args(["tui"]).command == "tui"
