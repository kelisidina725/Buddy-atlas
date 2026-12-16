"""检查更新 —— 程序里唯一会联网的地方。

其余功能都是本机文件读写。把网络访问收口在一个模块里，是为了让
「什么时候联网、访问哪个地址、会不会上传东西」在代码里一眼能查清：
启动时静默查一次，侧栏「检查更新」也可以手动查；只读 GitHub 的
Release 元数据，只把版本号、发布说明和下载地址显示出来。
下载交给浏览器，程序内不下载、不校验、不安装，也不发送本机数据。

三个只读数据源（GitHub 优先，全不通再切 Gitee）：
  - api.github.com 的 releases/latest：字段全、带附件直链，优先用；
    但未认证请求按出口 IP 限额 60 次/小时，共享代理（Clash 等）的出口
    很容易撞满 → HTTP 403。
  - github.com 的 releases.atom：网页 feed，不占 API 配额；API 报错时
    降级读它，拿得到版本号与发布说明，但没有附件元数据。附件名固定，
    此时按 GitHub 的固定下载地址拼出两个直链。
  - gitee.com/api/v5 的 releases/latest：GitHub 两条路都不通时的备用
    渠道，返回的 Release 页面与附件直链也一并指向 Gitee，点下载不再
    依赖 GitHub。匿名调用同样有限流（403/429），失败时如实报错。

打包配置 wbsync.spec 原先为了「纯离线」排掉了 urllib.request、http、
email 和 libssl/libcrypto 两个 DLL。现在要放行它们，否则源码里能跑、
打包出的 exe 会在启动检查或点开检查更新那一刻 ImportError。
"""
from __future__ import annotations

import json
import re
import ssl
import urllib.error
import urllib.request
import xml.etree.ElementTree as ET
from dataclasses import dataclass
from typing import Iterable

REPO = "kelisidina725/Buddy-atlas"
GITEE_REPO = "kelisidina725/buddy-atlas"
LATEST_API = f"https://api.github.com/repos/{REPO}/releases/latest"
ATOM_FEED = f"https://github.com/{REPO}/releases.atom"
RELEASES_PAGE = f"https://github.com/{REPO}/releases/latest"
DOWNLOAD_PAGE = f"https://github.com/{REPO}/releases/latest/download"
GITEE_LATEST_API = (
    f"https://gitee.com/api/v5/repos/{GITEE_REPO}/releases/latest"
)
GITEE_RELEASES_PAGE = f"https://gitee.com/{GITEE_REPO}/releases/latest"
GITEE_DOWNLOAD_PAGE = f"https://gitee.com/{GITEE_REPO}/releases/download"
_USER_AGENT = "Buddy-atlas-update-check"
_ATOM_NS = "{http://www.w3.org/2005/Atom}"

# 两个附件名固定不带版本号，升级时关掉程序覆盖同名文件即可。
PORTABLE_ASSET = "Buddy-atlas.exe"
INSTALLER_ASSET = "Buddy-atlas-Setup.exe"


class UpdateError(Exception):
    """能直接显示给用户的失败原因。"""


@dataclass(frozen=True)
class ReleaseInfo:
    """一次查询的结果：版本、说明与两个下载地址。"""

    tag: str
    version: tuple[int, int, int] | None
    title: str
    page_url: str
    notes: str
    published_at: str
    # 免安装单文件与 Setup 安装包的直链；Atom 降级时按固定地址拼。
    portable_url: str = ""
    installer_url: str = ""
    # "api" = 来自 releases/latest，字段齐全；"atom" = API 失败后降级读
    # releases.atom 的兜底结果：版本号与说明可用，附件直链靠固定地址拼；
    # "gitee" = GitHub 两条路都不通时切到 Gitee 的 releases/latest。
    source: str = "api"
    # "github" = 主渠道；"gitee" = 备用渠道，页面和直链都指向 Gitee。
    channel: str = "github"

    @property
    def from_fallback(self) -> bool:
        return self.source == "atom"

    @property
    def from_gitee(self) -> bool:
        return self.channel == "gitee"


def parse_version(text: str) -> tuple[int, int, int] | None:
    """从 `v1.14.0`、`1.14.0` 这类标签里取三段数字。

    GitHub 的 tag 可能带前缀或后缀，版本号也可能写成 `1.14`。取不到
    三段时返回 None，由调用方按「无法比较」处理，不猜。
    """
    m = re.search(r"(\d+)\.(\d+)(?:\.(\d+))?", str(text or ""))
    if m is None:
        return None
    return (int(m.group(1)), int(m.group(2)), int(m.group(3) or 0))


def is_newer(remote: tuple[int, int, int] | None, local: tuple[int, int, int]) -> bool:
    if remote is None:
        return False
    return remote > local


def fixed_asset_url(name: str) -> str:
    """附件名固定，按 GitHub 的 latest/download 固定格式拼直链。"""
    return f"{DOWNLOAD_PAGE}/{name}"


def gitee_fixed_asset_url(tag: str, name: str) -> str:
    """Gitee 发行版附件地址：/releases/download/<tag>/<文件名>。"""
    return f"{GITEE_DOWNLOAD_PAGE}/{tag}/{name}"


def _request(
    url: str, accept: str = "application/vnd.github+json"
) -> urllib.request.Request:
    return urllib.request.Request(
        url,
        headers={"User-Agent": _USER_AGENT, "Accept": accept},
    )


def _urlopen(url: str, timeout: float, accept: str = "application/vnd.github+json"):
    """先走系统代理；代理把 TLS 掐了就再试一次直连。

    有些机器装了抓包代理，系统代理能连上但对 api.github.com 的证书
    校验会失败。重试一次直连即可，两次都不通时抛第一次的原因，避免
    把「直连也不通」误报成代理问题。
    """
    req = _request(url, accept)
    try:
        return urllib.request.urlopen(req, timeout=timeout)
    except urllib.error.HTTPError:
        raise
    except (urllib.error.URLError, ssl.SSLError, OSError) as first:
        if not urllib.request.getproxies():
            raise
        opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
        try:
            return opener.open(req, timeout=timeout)
        except Exception:
            raise first from None


def _links_from_assets(assets: Iterable, fallback=None) -> tuple[str, str]:
    """从 API 的 assets 里按固定文件名取两个直链，缺哪个就拼哪个。

    纯函数，便于离线自检。Release 上未必两个附件都在（老版本只有 exe，
    某次发版也可能只传了 Setup），所以缺的按固定地址兜底，界面照常给出
    两个入口，点过去能下就下、不能下还有 Release 页面。
    """
    fallback = fallback or fixed_asset_url
    by_name: dict[str, str] = {}
    for asset in assets or []:
        if not isinstance(asset, dict):
            continue
        name = str(asset.get("name") or "")
        url = str(asset.get("browser_download_url") or "")
        if name and url:
            by_name[name.lower()] = url
    portable = by_name.get(PORTABLE_ASSET.lower()) or fallback(PORTABLE_ASSET)
    installer = (
        by_name.get(INSTALLER_ASSET.lower()) or fallback(INSTALLER_ASSET)
    )
    return portable, installer


def _fetch_latest_api(timeout: float) -> ReleaseInfo:
    """从 releases/latest 读取。字段最全，但 403 限额时会抛 UpdateError。"""
    try:
        with _urlopen(LATEST_API, timeout) as resp:
            data = json.load(resp)
    except urllib.error.HTTPError as exc:
        if exc.code == 404:
            raise UpdateError("这个仓库还没有发布过 Release。") from None
        raise UpdateError(f"GitHub 返回 HTTP {exc.code}，稍后再试。") from None
    except (urllib.error.URLError, ssl.SSLError, TimeoutError, OSError) as exc:
        raise UpdateError(f"连不上 GitHub：{exc}") from None
    except (ValueError, UnicodeDecodeError) as exc:
        raise UpdateError(f"GitHub 返回的内容读不懂：{exc}") from None

    if not isinstance(data, dict):
        raise UpdateError("GitHub 返回的格式不对。")

    portable, installer = _links_from_assets(data.get("assets") or [])
    tag = str(data.get("tag_name") or "")
    return ReleaseInfo(
        tag=tag,
        version=parse_version(tag),
        title=str(data.get("name") or tag or "最新版本"),
        page_url=str(data.get("html_url") or RELEASES_PAGE),
        notes=str(data.get("body") or ""),
        published_at=str(data.get("published_at") or ""),
        portable_url=portable,
        installer_url=installer,
        source="api",
    )


def _notes_to_text(html: str) -> str:
    """把 Atom 里 HTML 转义过的发布说明压成界面能直接显示的纯文本。

    Atom 的 <content type="html"> 实体解码后是一段 HTML。这里不引入 html
    模块（spec 的排除清单里有它），用最小实现去掉常见块级/行内标签，
    保留换行和列表层次即可 —— 只用于 QTextBrowser 展示，不解析语义。
    """
    text = html or ""
    # 块级标签与 <br> 转成换行，<li> 前补一个短横线
    text = re.sub(r"(?is)<li[^>]*>", "\n- ", text)
    text = re.sub(r"(?is)<br\s*/?>|</(?:p|div|h[1-6]|ul|ol|pre|blockquote)>", "\n", text)
    text = re.sub(r"(?s)<[^>]+>", "", text)  # 去掉剩余标签
    # html.unescape 不在可用清单里，手工还原常见实体
    for ent, ch in (
        ("&nbsp;", " "), ("&lt;", "<"), ("&gt;", ">"),
        ("&quot;", '"'), ("&#39;", "'"), ("&amp;", "&"),
    ):
        text = text.replace(ent, ch)
    lines = [ln.rstrip() for ln in text.splitlines()]
    return "\n".join(ln for ln in lines if ln.strip()).strip()


def _parse_atom(raw: bytes) -> ReleaseInfo:
    """把 releases.atom 的 XML 解析成 ReleaseInfo。纯函数，便于离线自检。"""
    try:
        root = ET.fromstring(raw)
    except ET.ParseError as exc:
        raise UpdateError(f"备用来源返回的内容读不懂：{exc}") from None

    entry = root.find(f"{_ATOM_NS}entry")
    if entry is None:
        raise UpdateError("这个仓库还没有发布过 Release。")

    def field(name: str) -> str:
        node = entry.find(f"{_ATOM_NS}{name}")
        return (node.text or "") if node is not None else ""

    # 页面链接用 <link rel="alternate" type="text/html">，比自行拼更可靠
    page_url = RELEASES_PAGE
    for link in entry.findall(f"{_ATOM_NS}link"):
        if link.get("rel") == "alternate":
            page_url = link.get("href") or page_url
            break

    # <id> 形如 tag:github.com,2008:Repository/<repo_id>/v1.2.3，取末段即 tag
    raw_id = field("id")
    tag = raw_id.rsplit("/", 1)[-1] if "/" in raw_id else ""
    return ReleaseInfo(
        tag=tag,
        version=parse_version(tag),
        title=field("title") or tag or "最新版本",
        page_url=page_url,
        notes=_notes_to_text(field("content")),
        published_at=field("updated"),
        # 附件名固定，Atom 没有附件字段，直接按固定地址拼。
        portable_url=fixed_asset_url(PORTABLE_ASSET),
        installer_url=fixed_asset_url(INSTALLER_ASSET),
        source="atom",
    )


def _fetch_latest_atom(timeout: float) -> ReleaseInfo:
    """API 失败时的兜底数据源：读 github.com 的 releases.atom。

    网页 feed 不占 api.github.com 的 60 次/小时配额，和 API 撞 403 的
    共享出口也能读到。取不到附件元数据，但附件名固定，直链照常拼得出来。
    """
    try:
        with _urlopen(ATOM_FEED, timeout) as resp:
            raw = resp.read()
    except urllib.error.HTTPError as exc:
        raise UpdateError(f"备用来源返回 HTTP {exc.code}。") from None
    except (urllib.error.URLError, ssl.SSLError, TimeoutError, OSError) as exc:
        raise UpdateError(f"连不上备用来源：{exc}") from None
    return _parse_atom(raw)


def _fetch_latest_gitee(timeout: float) -> ReleaseInfo:
    """GitHub 不通时的备用来源：Gitee 的 releases/latest。

    返回的页面与附件地址都指向 Gitee，界面按钮跟着换文案，点下载不再
    依赖 GitHub。Gitee 匿名接口也有限流，403/429 时如实报错。
    """
    try:
        with _urlopen(
            GITEE_LATEST_API, timeout, accept="application/json"
        ) as resp:
            data = json.load(resp)
    except urllib.error.HTTPError as exc:
        if exc.code == 404:
            raise UpdateError("Gitee 仓库还没有发布过 Release。") from None
        if exc.code in (403, 429):
            raise UpdateError(
                f"Gitee 接口限流（HTTP {exc.code}），稍后再试。"
            ) from None
        raise UpdateError(f"Gitee 返回 HTTP {exc.code}，稍后再试。") from None
    except (urllib.error.URLError, ssl.SSLError, TimeoutError, OSError) as exc:
        raise UpdateError(f"连不上 Gitee：{exc}") from None
    except (ValueError, UnicodeDecodeError) as exc:
        raise UpdateError(f"Gitee 返回的内容读不懂：{exc}") from None

    if not isinstance(data, dict):
        raise UpdateError("Gitee 返回的格式不对。")
    tag = str(data.get("tag_name") or "")
    if not tag:
        raise UpdateError("Gitee 返回的内容里没有版本号。")

    portable, installer = _links_from_assets(
        data.get("assets") or [],
        fallback=lambda name: gitee_fixed_asset_url(tag, name),
    )
    return ReleaseInfo(
        tag=tag,
        version=parse_version(tag),
        title=str(data.get("name") or tag),
        page_url=str(
            data.get("html_url")
            or f"https://gitee.com/{GITEE_REPO}/releases/tag/{tag}"
        ),
        notes=str(data.get("body") or ""),
        published_at=str(data.get("created_at") or ""),
        portable_url=portable,
        installer_url=installer,
        source="gitee",
        channel="gitee",
    )


def fetch_latest(timeout: float = 10.0) -> ReleaseInfo:
    """读取最新 Release 的元数据。只查询，不下载任何东西。

    GitHub 优先：API（字段齐全）→ Atom（不占 API 配额）；GitHub 两条路
    都不通时切 Gitee 的 releases/latest 作备用渠道。三个来源都失败才报错。
    """
    github_error = ""
    try:
        return _fetch_latest_api(timeout)
    except UpdateError as exc:
        github_error = str(exc)
    try:
        return _fetch_latest_atom(timeout)
    except UpdateError:
        pass
    try:
        return _fetch_latest_gitee(timeout)
    except UpdateError as exc:
        raise UpdateError(
            f"GitHub 与 Gitee 都没查成：GitHub：{github_error}；Gitee：{exc}"
        ) from None
