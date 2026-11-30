"""构建 Buddy-atlas 安装包（NSIS）。

用法：
    python installer/build_installer.py                     # 当前用户安装版，输出 release/Buddy-atlas-Setup-<ver>.exe
    python installer/build_installer.py --per-machine       # 全机安装版（Program Files + UAC）
    python installer/build_installer.py --version 1.17.3    # 覆盖版本号（默认取 wbsync/__init__.py）

依赖：_tools/nsis/makensis.exe（NSIS 3.11 便携版，不入库）。
"""

from __future__ import annotations

import argparse
import hashlib
import re
import shutil
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
NSI = Path(__file__).resolve().parent / "Buddy-atlas.nsi"
MAKENSIS_CANDIDATES = (
    ROOT / "_tools" / "nsis" / "makensis.exe",
    Path(r"C:\Program Files (x86)\NSIS\makensis.exe"),
    Path(r"C:\Program Files\NSIS\makensis.exe"),
)


def read_version() -> str:
    text = (ROOT / "wbsync" / "__init__.py").read_text(encoding="utf-8")
    match = re.search(r'^__version__\s*=\s*"([^"]+)"', text, re.MULTILINE)
    if not match:
        raise SystemExit("无法从 wbsync/__init__.py 读取 __version__")
    return match.group(1)


def version4(version: str) -> str:
    parts = [p for p in re.split(r"[.\-+]", version) if p.isdigit()][:4]
    while len(parts) < 4:
        parts.append("0")
    return ".".join(parts)


def find_makensis() -> Path:
    for candidate in MAKENSIS_CANDIDATES:
        if candidate.is_file():
            return candidate
    found = shutil.which("makensis")
    if found:
        return Path(found)
    raise SystemExit(
        "未找到 makensis。请下载 NSIS 3.11 便携版并解压到 _tools/nsis/，"
        "或安装 NSIS 6 后再试。"
    )


def ensure_utf8_bom(path: Path) -> None:
    """NSIS 3 只在 UTF-8 BOM 下按 UTF-8 解析脚本，否则中文会乱码。"""
    data = path.read_bytes()
    if not data.startswith(b"\xef\xbb\xbf"):
        path.write_bytes(b"\xef\xbb\xbf" + data)


def sha256(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as fp:
        for chunk in iter(lambda: fp.read(1 << 20), b""):
            digest.update(chunk)
    return digest.hexdigest().upper()


def main() -> int:
    parser = argparse.ArgumentParser(description="构建 Buddy-atlas 安装包")
    parser.add_argument("--version", default=None, help="覆盖版本号，默认取 wbsync.__version__")
    parser.add_argument(
        "--payload",
        default=str(ROOT / "release" / "Buddy-atlas.exe"),
        help="被安装的主程序 exe",
    )
    parser.add_argument("--out", default=None, help="输出路径")
    parser.add_argument("--per-machine", action="store_true", help="全机安装（需要管理员权限）")
    args = parser.parse_args()

    version = args.version or read_version()
    payload = Path(args.payload)
    if not payload.is_file():
        raise SystemExit(f"主程序不存在：{payload}，请先执行 PyInstaller 打包")

    out = Path(args.out) if args.out else ROOT / "release" / f"Buddy-atlas-Setup-{version}.exe"
    out.parent.mkdir(parents=True, exist_ok=True)
    if out.exists():
        out.unlink()

    ensure_utf8_bom(NSI)
    makensis = find_makensis()

    cmd = [
        str(makensis),
        "/V2",  # 只输出警告与错误，便于发现脚本问题
        f"/DAPP_VERSION={version}",
        f"/DAPP_VERSION4={version4(version)}",
        f"/DPAYLOAD_EXE={payload}",
        f"/DOUTFILE={out}",
    ]
    if args.per_machine:
        cmd.append("/DPERMACHINE")
    cmd.append(str(NSI))

    print("== 构建安装包 ==")
    print(f"  版本号   : {version}")
    print(f"  主程序   : {payload} ({payload.stat().st_size:,} B)")
    print(f"  安装范围 : {'全机（管理员）' if args.per_machine else '当前用户（免管理员）'}")
    print(f"  输出     : {out}")
    result = subprocess.run(cmd, capture_output=True, text=True, encoding="utf-8", errors="replace")
    for stream in (result.stdout, result.stderr):
        if stream and stream.strip():
            print(stream.strip())

    if result.returncode != 0 or not out.is_file():
        print(f"构建失败，makensis 退出码 {result.returncode}")
        return 1

    print("== 构建完成 ==")
    print(f"  大小   : {out.stat().st_size:,} B")
    print(f"  SHA-256: {sha256(out)}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
