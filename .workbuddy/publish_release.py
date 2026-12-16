# -*- coding: utf-8 -*-
"""幂等发布：创建 release（含 tag）+ 上传 exe 与安装包，随后只读验收。

只在 pre_publish_check --live 的 gate=PASS、决策表为 CREATE 后运行。
token 从 git credential 读，仅在内存，不回显、不落盘。
重复运行：release / asset 已存在且一致则 SKIP，不一致时报 CONFLICT 由人工处理。

版本号不写死：直接读 wbsync/__init__.py 的 __version__，与 exe 文件属性同源。
两条附件同为稳定名（不带版本号），升级入口不必随版本改：
  Buddy-atlas.exe        单文件免安装版，覆盖即升级
  Buddy-atlas-Setup.exe  安装版，重跑即就地升级
"""
from __future__ import annotations

import hashlib
import json
import re
import subprocess
import sys
import urllib.error
import urllib.request
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
REPO = "kelisidina725/Buddy-atlas"
API = f"https://api.github.com/repos/{REPO}"


def version() -> str:
    text = (ROOT / "wbsync" / "__init__.py").read_text(encoding="utf-8")
    m = re.search(r'^__version__\s*=\s*["\']([^"\']+)["\']', text, re.M)
    if not m:
        raise RuntimeError("读不到 wbsync/__init__.py 的 __version__")
    return m.group(1).strip()


VER = version()
TAG = f"v{VER}"
NAME = f"Buddy-atlas {TAG}"
# (发布用附件名, 本地产物路径)
ASSETS = [
    ("Buddy-atlas.exe", ROOT / "release" / "Buddy-atlas.exe"),
    ("Buddy-atlas-Setup.exe", ROOT / "release" / f"Buddy-atlas-Setup-{VER}.exe"),
]
# 发布说明沿用 git commit 的写法：一行标题 + 一句说明即可，不再铺长篇章节。
# 发版前把下面两行替换成本次的标题与概述。
BODY = """feat: 检查更新接入 Gitee 备用渠道，弹窗只留双渠道入口

GitHub 两条路都不通时自动切 Gitee 的 Release；检查更新弹窗固定并排「去 GitHub 下载 / 去 Gitee 下载」两个入口，撤掉两个附件按钮；GitHub Release 附件由 Actions 自动搬运到 Gitee 发行版。
"""


def token() -> str:
    p = subprocess.run(
        ["git", "credential", "fill"],
        input=b"protocol=https\nhost=github.com\n\n", capture_output=True,
    )
    for line in p.stdout.decode(errors="replace").splitlines():
        if line.startswith("password="):
            return line[len("password="):]
    raise RuntimeError("git credential 中没有 token")


TOK = token()


def api(method: str, url: str, *, payload=None, data: bytes | None = None,
        ctype: str = "application/vnd.github+json",
        allow_404: bool = False):
    """发一次 API 请求。

    `allow_404=True` 用于「先查后建」与「删除附件」这类幂等写法：
    对象不存在是正常状态，返回 (404, {}) 而不是抛异常。
    """
    headers = {
        "Authorization": f"Bearer {TOK}",
        "Accept": "application/vnd.github+json",
        "User-Agent": "buddy-atlas-publish",
        "X-GitHub-Api-Version": "2022-11-28",
        "Content-Type": ctype,
    }
    req_body = data if data is not None else (
        json.dumps(payload).encode() if payload is not None else None
    )
    req = urllib.request.Request(url, data=req_body, headers=headers, method=method)
    try:
        with urllib.request.urlopen(req, timeout=120) as r:
            body = r.read().decode("utf-8", "replace")
            # 空响应体不解析：204 / 删除类请求返回空串，json.loads 会炸
            return r.status, (json.loads(body) if body.strip() else {})
    except urllib.error.HTTPError as e:
        body = e.read().decode("utf-8", "replace")
        parsed = json.loads(body) if body.strip() else {}
        if e.code == 404 and allow_404:
            return e.code, parsed
        raise RuntimeError(f"{method} {url} -> HTTP {e.code}: {str(parsed)[:300]}") from None


def main(replace_asset: bool = False) -> int:
    metas = []
    for name, path in ASSETS:
        assert path.is_file(), f"找不到产物 {path}"
        metas.append({
            "name": name,
            "path": path,
            "size": path.stat().st_size,
            "digest": "sha256:" + hashlib.sha256(path.read_bytes()).hexdigest(),
        })
    print(f"版本 {VER}")
    for m in metas:
        print(f"  产物 {m['name']}: {m['size']} B {m['digest'][:20]}…")

    # 1) release：已存在则校验 tag 一致性，否则创建（自动建 tag）
    st, rel = api("GET", f"{API}/releases/tags/{TAG}", allow_404=True)
    if st == 404:
        st, rel = api("POST", f"{API}/releases", payload={
            "tag_name": TAG, "name": NAME, "body": BODY,
            "target_commitish": "main", "draft": False, "prerelease": False,
        })
        print(f"[CREATE] release {TAG} -> {rel.get('html_url')}")
    else:
        ok = rel.get("tag_name") == TAG and not rel.get("draft")
        print(f"[SKIP] release {TAG} 已存在" + ("" if ok else "（状态异常！）"))
        if not ok:
            return 1
        # 已存在时同步正文（发布说明可能改过），只读回读校验在最后统一做
        api("PATCH", f"{API}/releases/{rel['id']}", payload={"body": BODY})
        print(f"[PATCH] 发布说明已同步")

    rel_id = rel["id"]
    upload_url = rel["upload_url"].split("{", 1)[0]

    # 2) assets：逐个比对 size/digest，一致则 SKIP，否则上传
    for m in metas:
        _, assets = api("GET", f"{API}/releases/{rel_id}/assets")
        hit = next((a for a in assets if a.get("name") == m["name"]), None)
        if hit and hit.get("size") == m["size"] and hit.get("digest") == m["digest"]:
            print(f"[SKIP] asset {m['name']} 已存在且一致")
            continue
        if hit and not replace_asset:
            print(f"[WARN] asset {m['name']} 已存在但不一致"
                  f"（size={hit.get('size')} digest={hit.get('digest')}），冲突须人工处理")
            return 1
        if hit:
            api("DELETE", f"{API}/releases/assets/{hit['id']}", allow_404=True)
            print(f"[REPLACE] 已删除旧附件 {m['name']}")
        _, up = api("POST", f"{upload_url}?name={m['name']}", data=m["path"].read_bytes(),
                    ctype="application/octet-stream")
        print(f"[CREATE] asset {m['name']} -> {up.get('browser_download_url')}")

    # 3) 只读验收
    _, final = api("GET", f"{API}/releases/tags/{TAG}")
    _, final_assets = api("GET", f"{API}/releases/{final['id']}/assets")
    checks = {
        f"tag_name == {TAG}": final.get("tag_name") == TAG,
        "非 draft/prerelease": not final.get("draft") and not final.get("prerelease"),
    }
    for m in metas:
        a = next((x for x in final_assets if x.get("name") == m["name"]), {})
        checks[f"{m['name']} size 一致"] = a.get("size") == m["size"]
        checks[f"{m['name']} digest 一致"] = a.get("digest") == m["digest"]
    body = str(final.get("body") or "")
    # 校验锚点取自当前 BODY 的首行，不写死某一版的文案 —— 否则每次发版
    # 都要回来改这一行，改漏了就是「发布其实成功、验收却报 FAIL」。
    anchor = BODY.strip().splitlines()[0]
    checks["发布说明已更新"] = anchor in body

    print("\n=== 远端验收 ===")
    for k, v in checks.items():
        print(f"  [{'PASS' if v else 'FAIL'}] {k}")
    print(f"\nrelease: {final.get('html_url')}")
    print("RESULT: " + ("PASS" if all(checks.values()) else "FAIL"))
    return 0 if all(checks.values()) else 1


if __name__ == "__main__":
    import argparse

    ap = argparse.ArgumentParser(description="幂等发布：创建 release + 上传 exe")
    ap.add_argument(
        "--replace-asset",
        action="store_true",
        help="附件已存在但字节不一致时，删除旧附件后重传（默认报 CONFLICT 交人工处理）",
    )
    args = ap.parse_args()
    try:
        sys.exit(main(replace_asset=args.replace_asset))
    except Exception as e:  # noqa: BLE001
        print(f"ERROR: {type(e).__name__}: {e}", file=sys.stderr)
        sys.exit(2)
