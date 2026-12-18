# -*- coding: utf-8 -*-
"""幂等发布：创建 release（含 tag）+ 上传 exe 与安装包，随后只读验收；
GitHub 验收通过后，再用本机网络把同一版附件同步到 Gitee 发行版。

只在 pre_publish_check --live 的 gate=PASS、决策表为 CREATE 后运行。
GitHub token 从 git credential 读，仅在内存，不回显、不落盘。
Gitee token 取环境变量 GITEE_TOKEN，或本机忽略文件 .workbuddy/gitee_token.txt。
重复运行：release / asset 已存在且一致则 SKIP，不一致时报 CONFLICT 由人工处理。

版本号不写死：直接读 wbsync/__init__.py 的 __version__，与 exe 文件属性同源。
两条附件同为稳定名（不带版本号），升级入口不必随版本改：
  Buddy-atlas.exe        单文件免安装版，覆盖即升级
  Buddy-atlas-Setup.exe  安装版，重跑即就地升级
"""
from __future__ import annotations

import hashlib
import json
import os
import re
import subprocess
import sys
import urllib.error
import urllib.parse
import urllib.request
import uuid
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
REPO = "kelisidina725/Buddy-atlas"
API = f"https://api.github.com/repos/{REPO}"
GITEE_OWNER = "kelisidina725"
GITEE_REPO = "buddy-atlas"
GITEE_API = f"https://gitee.com/api/v5/repos/{GITEE_OWNER}/{GITEE_REPO}"
# 固定推荐地址：不带版本号，永远指向最新一版 Gitee 发行版
GITEE_LATEST_URL = f"https://gitee.com/{GITEE_OWNER}/{GITEE_REPO}/releases/latest"
RECOMMEND_LINE = f"推荐从 Gitee 下载（国内速度更快）：{GITEE_LATEST_URL}"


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
# 发版前把下面三引号内替换成本次的标题与概述；末尾的 Gitee 推荐地址固定拼接。
BODY_NOTES = """release: 刷新积分合并 token 按需续期，官方登录域名切到 workbuddy.cn

- 「刷新积分」改名为「刷新积分&token」：刷积分后对临近过期（剩余 < 3 天）的账号顺带续期 token，
  其余跳过不打接口；汇总弹窗追加 Token 摘要。详情面板独立的「刷新 Token」按钮保留，仍为强制刷新。
- 官方扫码登录域名切到 www.workbuddy.cn，与客户端登录页品牌一致，登录流程不变。
- GitHub Release 验收通过后由本机同步 Gitee 发行版，两个附件复用同一份产物。
"""
BODY = BODY_NOTES.rstrip() + "\n\n" + RECOMMEND_LINE + "\n"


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
        with urllib.request.urlopen(req, timeout=600) as r:
            body = r.read().decode("utf-8", "replace")
            # 空响应体不解析：204 / 删除类请求返回空串，json.loads 会炸
            return r.status, (json.loads(body) if body.strip() else {})
    except urllib.error.HTTPError as e:
        body = e.read().decode("utf-8", "replace")
        parsed = json.loads(body) if body.strip() else {}
        if e.code == 404 and allow_404:
            return e.code, parsed
        raise RuntimeError(f"{method} {url} -> HTTP {e.code}: {str(parsed)[:300]}") from None


# ---------------------------------------------------------------- Gitee 同步
# 复用 GitHub Release 同一份构建产物，不重新构建；走本机网络上传（GitHub 托管
# runner 往 Gitee 传大附件会挂起）。校验同样幂等：名称 + size 都对得上就跳过。


def gitee_token() -> str:
    tok = os.environ.get("GITEE_TOKEN", "").strip()
    if tok:
        return tok
    path = ROOT / ".workbuddy" / "gitee_token.txt"
    if path.is_file():
        for line in path.read_text(encoding="utf-8-sig").splitlines():
            line = line.strip()
            if line and not line.startswith("#"):
                return line
    raise RuntimeError(
        "缺少 GITEE_TOKEN：设置环境变量，或写入 .workbuddy/gitee_token.txt（已忽略不入库）"
    )


def _multipart(fields: dict[str, str], filename: str, blob: bytes) -> tuple[bytes, str]:
    """application/x-www-form-urlencoded 之外的附件上传体，只用标准库。"""
    boundary = "----buddyatlas" + uuid.uuid4().hex
    parts: list[bytes] = []
    for key, value in fields.items():
        parts.append(
            f'--{boundary}\r\nContent-Disposition: form-data; name="{key}"\r\n\r\n'.encode()
        )
        parts.append(str(value).encode("utf-8") + b"\r\n")
    parts.append(
        (
            f'--{boundary}\r\nContent-Disposition: form-data; name="file"; '
            f'filename="{filename}"\r\nContent-Type: application/octet-stream\r\n\r\n'
        ).encode()
    )
    parts.append(blob)
    parts.append(f"\r\n--{boundary}--\r\n".encode())
    return b"".join(parts), f"multipart/form-data; boundary={boundary}"


def gitee_api(
    method: str,
    path: str,
    *,
    form: dict[str, str] | None = None,
    files: dict | None = None,
    allow_404: bool = False,
    timeout: int = 300,
):
    """发一次 Gitee OpenAPI 请求；错误信息只带路径，不带 access_token。"""
    tok = gitee_token()
    url = GITEE_API + path
    headers = {"User-Agent": "buddy-atlas-publish", "Accept": "application/json"}
    data: bytes | None = None
    if files is not None:
        fields = dict(form or {})
        fields["access_token"] = tok
        data, headers["Content-Type"] = _multipart(fields, files["filename"], files["content"])
    elif form is not None:
        payload = dict(form)
        payload["access_token"] = tok
        data = urllib.parse.urlencode(payload).encode()
        headers["Content-Type"] = "application/x-www-form-urlencoded"
    else:
        url += "?" + urllib.parse.urlencode({"access_token": tok})
    req = urllib.request.Request(url, data=data, headers=headers, method=method)
    try:
        with urllib.request.urlopen(req, timeout=timeout) as r:
            raw = r.read().decode("utf-8", "replace")
            return r.status, (json.loads(raw) if raw.strip() else {})
    except urllib.error.HTTPError as e:
        raw = e.read().decode("utf-8", "replace")
        try:
            parsed = json.loads(raw) if raw.strip() else {}
        except ValueError:
            parsed = raw[:300]
        if e.code == 404 and allow_404:
            return e.code, parsed
        raise RuntimeError(
            f"GITEE {method} {path} -> HTTP {e.code}: {str(parsed)[:300]}"
        ) from None
    except (urllib.error.URLError, TimeoutError, OSError) as e:
        reason = getattr(e, "reason", e)
        raise RuntimeError(f"GITEE {method} {path} 连接失败：{reason}") from None


def sync_gitee(metas: list[dict], replace_asset: bool = False) -> bool:
    """在 Gitee 建同 tag 发行版并上传两个附件，随后只读回读验收。"""
    print(f"\n=== 同步 Gitee {TAG} ===")
    # Gitee 对「尚无该 tag 的发行版」返回 HTTP 200 + body null（404 也按不存在处理）
    st, rel = gitee_api("GET", f"/releases/tags/{TAG}", allow_404=True)
    if not (isinstance(rel, dict) and rel.get("id")):
        _, rel = gitee_api(
            "POST",
            "/releases",
            form={
                "tag_name": TAG,
                "name": NAME,
                "body": BODY,
                "target_commitish": "main",
                "prerelease": "false",
            },
        )
        if not (isinstance(rel, dict) and rel.get("id")):
            print(f"[GITEE FAIL] 创建发行版失败：{str(rel)[:300]}")
            return False
        print(f"[GITEE CREATE] release {TAG} -> id={rel['id']}")
    else:
        if rel.get("tag_name") != TAG:
            print(f"[GITEE FAIL] 已有发行版 tag 不一致：{rel.get('tag_name')}")
            return False
        # 已存在时同步名称与说明（发布说明可能改过），与 GitHub 侧一致
        gitee_api(
            "PATCH",
            f"/releases/{rel['id']}",
            form={
                "tag_name": TAG,
                "name": NAME,
                "body": BODY,
                "target_commitish": "main",
                "prerelease": "false",
            },
        )
        print(f"[GITEE SKIP] release {TAG} 已存在 id={rel['id']}（说明已同步）")

    rel_id = rel["id"]
    for m in metas:
        _, files = gitee_api("GET", f"/releases/{rel_id}/attach_files")
        existing = files if isinstance(files, list) else []
        hit = next(
            (a for a in existing if isinstance(a, dict) and a.get("name") == m["name"]),
            None,
        )
        if hit and hit.get("size") == m["size"]:
            print(f"[GITEE SKIP] asset {m['name']} 已存在且一致")
            continue
        if hit and not replace_asset:
            print(
                f"[GITEE WARN] asset {m['name']} 已存在但不一致"
                f"（size={hit.get('size')} 本地={m['size']}），冲突须人工处理"
            )
            return False
        if hit:
            gitee_api(
                "DELETE",
                f"/releases/{rel_id}/attach_files/{hit['id']}",
                allow_404=True,
            )
            print(f"[GITEE REPLACE] 已删除旧附件 {m['name']}")
        _, up = gitee_api(
            "POST",
            f"/releases/{rel_id}/attach_files",
            files={"filename": m["name"], "content": m["path"].read_bytes()},
        )
        if not (isinstance(up, dict) and up.get("browser_download_url")):
            print(f"[GITEE FAIL] 上传附件 {m['name']} 失败：{str(up)[:300]}")
            return False
        print(f"[GITEE CREATE] asset {m['name']} -> {up.get('browser_download_url')}")

    # 只读验收
    _, final = gitee_api("GET", f"/releases/tags/{TAG}")
    _, final_files = gitee_api("GET", f"/releases/{rel_id}/attach_files")
    final_files = final_files if isinstance(final_files, list) else []
    checks = {
        f"tag_name == {TAG}": isinstance(final, dict) and final.get("tag_name") == TAG,
        "非 prerelease": not (final or {}).get("prerelease"),
    }
    for m in metas:
        a = next(
            (x for x in final_files if isinstance(x, dict) and x.get("name") == m["name"]),
            {},
        )
        checks[f"{m['name']} size 一致"] = a.get("size") == m["size"]
        checks[f"{m['name']} 有下载地址"] = bool(a.get("browser_download_url"))
    body = str((final or {}).get("body") or "")
    anchor = BODY.strip().splitlines()[0]
    checks["发布说明已更新"] = anchor in body

    print("\n=== Gitee 远端验收 ===")
    for k, v in checks.items():
        print(f"  [{'PASS' if v else 'FAIL'}] {k}")
    print(f"\ngitee release: https://gitee.com/{GITEE_OWNER}/{GITEE_REPO}/releases/tag/{TAG}")
    print("GITEE RESULT: " + ("PASS" if all(checks.values()) else "FAIL"))
    return all(checks.values())


def load_metas() -> list[dict]:
    metas = []
    for name, path in ASSETS:
        assert path.is_file(), f"找不到产物 {path}"
        metas.append({
            "name": name,
            "path": path,
            "size": path.stat().st_size,
            "digest": "sha256:" + hashlib.sha256(path.read_bytes()).hexdigest(),
        })
    return metas


def publish_github(metas: list[dict], replace_asset: bool = False) -> int:
    print(f"\n=== 发布 GitHub {TAG} ===")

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
    ok = all(checks.values())
    print("RESULT: " + ("PASS" if ok else "FAIL"))
    return 0 if ok else 1


def main(
    replace_asset: bool = False,
    skip_gitee: bool = False,
    gitee_only: bool = False,
) -> int:
    metas = load_metas()
    print(f"版本 {VER}")
    for m in metas:
        print(f"  产物 {m['name']}: {m['size']} B {m['digest'][:20]}…")
    if not gitee_only:
        code = publish_github(metas, replace_asset)
        if code != 0:
            return code
    if not skip_gitee:
        if not sync_gitee(metas, replace_asset):
            return 1
    print("\nALL RESULT: PASS")
    return 0


if __name__ == "__main__":
    import argparse

    ap = argparse.ArgumentParser(
        description="幂等发布：GitHub 建 release 上传 exe，随后本机同步 Gitee"
    )
    ap.add_argument(
        "--replace-asset",
        action="store_true",
        help="附件已存在但字节不一致时，删除旧附件后重传（默认报 CONFLICT 交人工处理）",
    )
    ap.add_argument(
        "--skip-gitee",
        action="store_true",
        help="只发 GitHub Release，不同步 Gitee",
    )
    ap.add_argument(
        "--gitee-only",
        action="store_true",
        help="跳过 GitHub，只把本地产物同步到 Gitee（补传 / 单独重试）",
    )
    args = ap.parse_args()
    try:
        sys.exit(
            main(
                replace_asset=args.replace_asset,
                skip_gitee=args.skip_gitee,
                gitee_only=args.gitee_only,
            )
        )
    except Exception as e:  # noqa: BLE001
        print(f"ERROR: {type(e).__name__}: {e}", file=sys.stderr)
        sys.exit(2)
