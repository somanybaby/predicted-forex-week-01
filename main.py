#!/usr/bin/env python3
"""Sandbox entry point for predicted-forex-week-01.

Copies PREDICTED.json from MAKEFUN_BOT_DIR (defaults to this script's directory)
into MAKEFUN_OUTPUT_DIR (defaults to /output) and sets file mode 0644.
"""

import os
import shutil


def copy_binding_file() -> None:
    script_dir = os.path.dirname(os.path.abspath(__file__))
    source_dir = os.environ.get("MAKEFUN_BOT_DIR") or script_dir
    target_dir = os.environ.get("MAKEFUN_OUTPUT_DIR") or "/output"

    src_path = os.path.join(source_dir, "PREDICTED.json")
    dst_path = os.path.join(target_dir, "PREDICTED.json")

    os.makedirs(target_dir, exist_ok=True)
    shutil.copyfile(src_path, dst_path)
    os.chmod(dst_path, 0o644)

    size = os.path.getsize(dst_path)
    print(f"Installed {dst_path} from {src_path} ({size} bytes, mode 0644)", flush=True)


if __name__ == "__main__":
    copy_binding_file()
