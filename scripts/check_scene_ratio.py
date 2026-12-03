"""Check the exported pixel dimensions of scene PNGs before preview or delivery."""
import argparse
from pathlib import Path
import struct


def check_scene(path):
    with path.open("rb") as stream:
        return check_scene_header(stream.read(24), path)


def check_scene_header(header, path):
    if len(header) != 24 or header[:16] != b"\x89PNG\r\n\x1a\n\x00\x00\x00\rIHDR":
        raise ValueError(f"{path} 缺少有效的 PNG 尺寸信息")
    width, height = struct.unpack(">II", header[16:])
    if not width or not height or width * 9 != height * 16:
        raise ValueError(f"{path} 为 {width} × {height}，场景成图须为 16:9 横图")
    return width, height


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("scenes", nargs="+", type=Path)
    for scene in parser.parse_args().scenes:
        try:
            width, height = check_scene(scene)
        except (OSError, ValueError) as exc:
            parser.exit(1, f"{exc}\n")
        print(f"{scene}  {width} × {height}")
