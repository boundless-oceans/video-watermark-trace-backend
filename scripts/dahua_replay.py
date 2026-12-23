"""Replay local Dahua main-stream DAV index pages without device credentials."""

import argparse
import json
import re
from datetime import timedelta, timezone
from pathlib import Path

from vwt_api.dahua_catalog import CatalogError, MAX_PAGE_BYTES, search_pages
from vwt_api.nvr import _segment


def device_zone(text):
    if not re.fullmatch(r"[+-][0-9]{2}:[0-5][0-9]", text):
        raise ValueError
    offset = timedelta(hours=int(text[1:3]), minutes=int(text[4:]))
    if offset > timedelta(hours=14) or text == "-00:00":
        raise ValueError
    return timezone(-offset if text.startswith("-") else offset)


def read_pages(paths):
    for path in paths:
        if path.drive.startswith("\\\\") or not path.is_file():
            raise CatalogError("page_unavailable")
        with path.open("rb") as file:
            yield file.read(MAX_PAGE_BYTES + 1)


def main(argv=None):
    parser = argparse.ArgumentParser(description="离线核对大华主码流 DAV 录像索引，不连接设备。")
    parser.add_argument("pages", nargs="+", type=Path, help="按响应顺序排列的本地文件，含 found=0 结束页")
    parser.add_argument("--track", required=True, help="查询通道，从 1 开始")
    parser.add_argument("--device-offset", required=True, help="录像机固定时区偏移，例如 +08:00")
    parser.add_argument("--start", required=True, help="查询起点，ISO 8601 带时区")
    parser.add_argument("--end", required=True, help="查询终点，ISO 8601 带时区")
    args = parser.parse_args(argv)
    try:
        query = _segment(args.track, args.start, args.end)
        result = search_pages(read_pages(args.pages), query, device_zone(args.device_offset))
    except CatalogError as exc:
        result = {"status": str(exc)}
    except OSError:
        result = {"status": "page_unavailable"}
    except (ValueError, OverflowError):
        result = {"status": "invalid_query"}
    print(json.dumps({"source": "dahua_offline", **result}))
    return 0 if result["status"] == "search_complete" else 1


if __name__ == "__main__":
    raise SystemExit(main())
