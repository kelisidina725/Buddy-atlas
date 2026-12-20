"""客户端日志只读探针：识别「会话被服务端吊销」与「刷新被拒」。

## 为什么需要它

2026-12-20 排查结论：软件内官方登录签发的会话，客户端首次刷新虽然成功，
但服务端会在数十秒内经推送通道下发 `auth.session.revoked` 吊销整族会话，
随后刷新接口返回 401。客户端表现为弹「登录已过期」并登出，而本工具侧只
看到「切换成功但账号又变回去了」—— 因为切换后校验（`_verify_followed`）
只比对 UID，读不出「这次失败是服务端吊销，不是我们写错了」。

## 边界

- **只读**：只按行扫日志，不写、不删、不改任何客户端文件。
- **只看时间窗口内**：从调用方给的起点往后找，历史记录不参与判定，
  否则一个月前的吊销会让今天的正常切换被误报。
- **读不到就当没有**：日志缺失、格式变化、被轮转，一律返回「未发现」，
  绝不因为没有证据就断言「被吊销」。
- 日志里可能带 token / 账号信息，因此对外只给布尔结论与时间，不回传原文。
"""
from __future__ import annotations

import os
from datetime import datetime, timedelta, timezone
from pathlib import Path

# 客户端把日志按天归档在 <配置根>/logs/<YYYY-MM-DD>/<name>.log，
# 另有若干不带日期的滚动文件在 <配置根>/logs/ 下。
_REVOKED_TOKEN = "auth.session.revoked"
_REFRESH_OP = "login.session.refresh"
# 单次判定的扫描体量上限：日志能达到十几 MB，切换校验只需要最近这段。
_MAX_READ_BYTES = 4 * 1024 * 1024
_CANDIDATE_DIRS = 3  # 当天 + 前一天 + 再前一天就够了


def logs_root(base: str | os.PathLike[str] | None = None) -> Path:
    """客户端日志根目录。`base` 用于单测注入假 home。"""
    if base is not None:
        return Path(base) / ".workbuddy" / "logs"
    env = os.environ.get("WORKBUDDY_CONFIG_DIR", "").strip()
    if env:
        return Path(env) / "logs"
    return Path(os.path.expanduser("~")) / ".workbuddy" / "logs"


def _day_dirs(root: Path, since: datetime, until: datetime) -> list[Path]:
    """覆盖 [since, until] 的日期目录。

    ★ 目录名是**本地日期**，行首时间戳却是 **UTC**：东八区零点前后两者相差一天
      （UTC 16:00 之后本地已经是次日）。只按 UTC 日期算目录会漏掉「今天凌晨
      发生、写在昨天目录里」的吊销事件，所以本地日期范围前后各放宽一天。
      放宽只影响「读哪些文件」，是否算数仍由 `since <= moment <= until` 严格判定，
      历史事件不会被算到这一次。
    """
    out: list[Path] = []
    day = since.astimezone().date() - timedelta(days=1)
    last = until.astimezone().date() + timedelta(days=1)
    while day <= last:
        out.append(root / day.isoformat())
        day += timedelta(days=1)
    return out


def _recent_files(root: Path, since: datetime, until: datetime) -> list[Path]:
    """可能含目标事件的日志文件：日期目录下的全部 .log + 根目录的滚动文件。"""
    files: list[Path] = []
    for d in _day_dirs(root, since, until):
        try:
            files.extend(p for p in d.glob("*.log") if p.is_file())
        except OSError:
            continue
    try:
        files.extend(p for p in root.glob("*.log") if p.is_file())
    except OSError:
        pass
    return files


def _tail_text(path: Path, limit: int = _MAX_READ_BYTES) -> str:
    """读文件尾部：判定只关心最近这段，整读十几 MB 不值当。"""
    try:
        size = path.stat().st_size
        with path.open("rb") as fh:
            if size > limit:
                fh.seek(size - limit)
            raw = fh.read()
    except OSError:
        return ""
    return raw.decode("utf-8", errors="replace")


def _parse_iso(text: str) -> datetime | None:
    """解析日志行首的 ISO 时间（客户端用 UTC，带 Z）。"""
    try:
        cleaned = text.replace("Z", "+00:00")
        moment = datetime.fromisoformat(cleaned)
    except ValueError:
        return None
    if moment.tzinfo is None:
        moment = moment.replace(tzinfo=timezone.utc)
    return moment.astimezone(timezone.utc)


def find_revocation(
    since: datetime,
    base: str | os.PathLike[str] | None = None,
    until: datetime | None = None,
) -> datetime | None:
    """在 `since` 之后找出最近一次 `auth.session.revoked` 的时刻。

    返回 UTC 时间；没找到、或日志读不到，返回 None（不猜）。
    """
    until = until or datetime.now(timezone.utc)
    if since.tzinfo is None:
        since = since.replace(tzinfo=timezone.utc)
    root = logs_root(base)
    if not root.is_dir():
        return None

    latest: datetime | None = None
    for path in _recent_files(root, since, until):
        text = _tail_text(path)
        if not text or _REVOKED_TOKEN not in text:
            continue
        for line in text.splitlines():
            if _REVOKED_TOKEN not in line:
                continue
            # 形如：[2026-12-20T08:46:37.637Z] [pid=34760] [BACKEND_EVENT_IGNORED] type=auth.session.revoked
            head = line[1:line.index("]")] if line.startswith("[") and "]" in line else ""
            moment = _parse_iso(head) if head else None
            if moment is None:
                continue
            if since <= moment <= until and (latest is None or moment > latest):
                latest = moment
    return latest


def refresh_rejected(
    since: datetime,
    base: str | os.PathLike[str] | None = None,
    until: datetime | None = None,
) -> bool:
    """`since` 之后是否有「刷新登录态被拒（401/403）」的记录。

    network-failover.jsonl 里登录续期是一条 JSON 行，`httpStatus` 直接可读。
    """
    until = until or datetime.now(timezone.utc)
    if since.tzinfo is None:
        since = since.replace(tzinfo=timezone.utc)
    path = logs_root(base) / "network-failover.jsonl"
    if not path.is_file():
        return False
    text = _tail_text(path)
    if not text:
        return False
    import json

    for line in text.splitlines():
        if _REFRESH_OP not in line:
            continue
        try:
            doc = json.loads(line)
        except (json.JSONDecodeError, ValueError):
            continue
        if not isinstance(doc, dict):
            continue
        if doc.get("operation") != _REFRESH_OP:
            continue
        status = doc.get("httpStatus")
        if status not in (401, 403):
            continue
        moment = _parse_iso(str(doc.get("ts") or ""))
        if moment is not None and since <= moment <= until:
            return True
    return False


def revocation_note(
    since: datetime,
    base: str | os.PathLike[str] | None = None,
) -> str:
    """给界面/告警用的一句话：这次失败到底是不是服务端吊销。

    返回空串 = 没查到证据（不要据此下结论）；非空 = 可以直接展示的说明。
    """
    revoked_at = find_revocation(since, base)
    if revoked_at is None:
        if refresh_rejected(since, base):
            return (
                "客户端日志显示：切换后刷新登录态被服务端拒绝（401），"
                "会话已失效，不是本工具写入失败。"
            )
        return ""
    local = revoked_at.astimezone().strftime("%H:%M:%S")
    return (
        f"客户端日志显示：{local} 服务端主动吊销了这次登录会话"
        f"（auth.session.revoked）。会话不属于本机桌面长期会话时会出现这种"
        f"数十秒内的吊销，不是本工具写错认证文件。"
    )


def selftest_line(base: str | os.PathLike[str] | None = None) -> str:
    root = logs_root(base)
    return (
        "logwatch: 吊销/刷新被拒日志探针就绪"
        f"（{'日志目录可见' if root.is_dir() else '日志目录缺失，判定降级为未发现'}）"
    )
