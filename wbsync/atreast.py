"""WorkBuddy 5.6+ at-rest 加密信封的解锁（纯 Python，无第三方加密依赖）。

参照参考实现 `qoder-trae-workbuddy-switch` 的 `at_rest.rs`：

    ELECTRON_RUN_AS_NODE=1 WorkBuddy.exe probe.js
      └─ process._linkedBinding("electron_browser_workbuddy_storage").loggerGet()
           └─ {version: 1, atRestSecretKey: "..."}

密码学参数（逐字对照客户端 `packages/at-rest-crypto`）：

- suite=1 / scheme="sym-v1" / AES-256-GCM / nonce 12B / tag 16B；
- protectorKey = sha256(utf8(atRestSecretKey))；
- keyId = sha256(protectorKey).hex[:16]，必须等于信封声明的 keyId；
- AAD 为 `framing="field"` 的 54 字节固定布局（见 `build_field_aad`）。

## 为什么解锁是安全的

客户端的字段解码器是「字符串原样用，否则按信封解」，明文照收；下次它自己
会重新封成信封。解锁后的凭据可直接用于签到 / 积分 / 刷新 Token，写回认证
文件也不会毁掉客户端登录态。

## 边界

- 只解密 `accessToken` / `refreshToken` / `nickname` 这类字段信封，不碰文件级
  `keyblob`；
- 本模块不落盘；是否把明文写回凭据库由调用方决定（Vault / tokenrefresh）；
- 取钥只在确有信封字段时触发，且带进程级缓存；没有客户端时返回明确原因，
  不影响纯明文凭据的链路。
"""
from __future__ import annotations

import base64
import hashlib
import hmac
import json
import os
import struct
import subprocess
import tempfile
import time
from pathlib import Path
from typing import Any

AAD_DOMAIN = b"WB-AAD\0"
FORMAT_ID_FIELD = "WBEV1"
SCHEME_SYM_V1 = "sym-v1"
SUPPORTED_SUITE = 1
FRAMING_CODE_FIELD = 2
FIELD_AAD_LEN = 54
PROBE_TIMEOUT = 15.0

_ENVELOPE_KEY = "$wbEncrypted"
_ENVELOPE_BODY = "envelope"
AUTH_SECRET_KEYS = ("accessToken", "refreshToken", "nickname")
ACCOUNT_SECRET_KEYS = ("nickname", "accessToken", "refreshToken")

_KEY_PROBE_JS = r"""
try {
  var n = process._linkedBinding("electron_browser_workbuddy_storage");
  var p = JSON.parse(n.loggerGet());
  if (typeof p.atRestSecretKey !== "string" || p.atRestSecretKey.length === 0) {
    console.log(JSON.stringify({ ok: false, error: "missing-at-rest-secret-key" }));
  } else {
    console.log(JSON.stringify({ ok: true, atRestSecretKey: p.atRestSecretKey }));
  }
} catch (e) {
  console.log(JSON.stringify({ ok: false, error: String((e && e.message) || e) }));
}
"""

# ---------------------------------------------------------------- AES-256

_SBOX = (
    0x63, 0x7C, 0x77, 0x7B, 0xF2, 0x6B, 0x6F, 0xC5, 0x30, 0x01, 0x67, 0x2B, 0xFE, 0xD7, 0xAB, 0x76,
    0xCA, 0x82, 0xC9, 0x7D, 0xFA, 0x59, 0x47, 0xF0, 0xAD, 0xD4, 0xA2, 0xAF, 0x9C, 0xA4, 0x72, 0xC0,
    0xB7, 0xFD, 0x93, 0x26, 0x36, 0x3F, 0xF7, 0xCC, 0x34, 0xA5, 0xE5, 0xF1, 0x71, 0xD8, 0x31, 0x15,
    0x04, 0xC7, 0x23, 0xC3, 0x18, 0x96, 0x05, 0x9A, 0x07, 0x12, 0x80, 0xE2, 0xEB, 0x27, 0xB2, 0x75,
    0x09, 0x83, 0x2C, 0x1A, 0x1B, 0x6E, 0x5A, 0xA0, 0x52, 0x3B, 0xD6, 0xB3, 0x29, 0xE3, 0x2F, 0x84,
    0x53, 0xD1, 0x00, 0xED, 0x20, 0xFC, 0xB1, 0x5B, 0x6A, 0xCB, 0xBE, 0x39, 0x4A, 0x4C, 0x58, 0xCF,
    0xD0, 0xEF, 0xAA, 0xFB, 0x43, 0x4D, 0x33, 0x85, 0x45, 0xF9, 0x02, 0x7F, 0x50, 0x3C, 0x9F, 0xA8,
    0x51, 0xA3, 0x40, 0x8F, 0x92, 0x9D, 0x38, 0xF5, 0xBC, 0xB6, 0xDA, 0x21, 0x10, 0xFF, 0xF3, 0xD2,
    0xCD, 0x0C, 0x13, 0xEC, 0x5F, 0x97, 0x44, 0x17, 0xC4, 0xA7, 0x7E, 0x3D, 0x64, 0x5D, 0x19, 0x73,
    0x60, 0x81, 0x4F, 0xDC, 0x22, 0x2A, 0x90, 0x88, 0x46, 0xEE, 0xB8, 0x14, 0xDE, 0x5E, 0x0B, 0xDB,
    0xE0, 0x32, 0x3A, 0x0A, 0x49, 0x06, 0x24, 0x5C, 0xC2, 0xD3, 0xAC, 0x62, 0x91, 0x95, 0xE4, 0x79,
    0xE7, 0xC8, 0x37, 0x6D, 0x8D, 0xD5, 0x4E, 0xA9, 0x6C, 0x56, 0xF4, 0xEA, 0x65, 0x7A, 0xAE, 0x08,
    0xBA, 0x78, 0x25, 0x2E, 0x1C, 0xA6, 0xB4, 0xC6, 0xE8, 0xDD, 0x74, 0x1F, 0x4B, 0xBD, 0x8B, 0x8A,
    0x70, 0x3E, 0xB5, 0x66, 0x48, 0x03, 0xF6, 0x0E, 0x61, 0x35, 0x57, 0xB9, 0x86, 0xC1, 0x1D, 0x9E,
    0xE1, 0xF8, 0x98, 0x11, 0x69, 0xD9, 0x8E, 0x94, 0x9B, 0x1E, 0x87, 0xE9, 0xCE, 0x55, 0x28, 0xDF,
    0x8C, 0xA1, 0x89, 0x0D, 0xBF, 0xE6, 0x42, 0x68, 0x41, 0x99, 0x2D, 0x0F, 0xB0, 0x54, 0xBB, 0x16,
)
_RCON = (0x01, 0x02, 0x04, 0x08, 0x10, 0x20, 0x40, 0x80, 0x1B, 0x36)


def _xtime(b: int) -> int:
    b <<= 1
    if b & 0x100:
        b ^= 0x11B
    return b & 0xFF


def _expand_key_256(key: bytes) -> list[list[int]]:
    if len(key) != 32:
        raise ValueError("AES-256 需要 32 字节密钥")
    words = [list(key[4 * i:4 * i + 4]) for i in range(8)]
    for i in range(8, 60):
        temp = list(words[i - 1])
        if i % 8 == 0:
            temp = temp[1:] + temp[:1]
            temp = [_SBOX[b] for b in temp]
            temp[0] ^= _RCON[i // 8 - 1]
        elif i % 8 == 4:
            temp = [_SBOX[b] for b in temp]
        words.append([words[i - 8][j] ^ temp[j] for j in range(4)])
    return [[b for w in words[4 * r:4 * r + 4] for b in w] for r in range(15)]


def _aes_encrypt_block(block: bytes, round_keys: list[list[int]]) -> bytes:
    if len(block) != 16:
        raise ValueError("AES 块长度必须为 16")
    state = [block[i] ^ round_keys[0][i] for i in range(16)]
    for rnd in range(1, 14):
        state = [_SBOX[b] for b in state]
        state = [state[row + 4 * ((col + row) % 4)] for col in range(4) for row in range(4)]
        out = [0] * 16
        for c in range(4):
            i = 4 * c
            a0, a1, a2, a3 = state[i:i + 4]
            t = a0 ^ a1 ^ a2 ^ a3
            out[i] = a0 ^ t ^ _xtime(a0 ^ a1)
            out[i + 1] = a1 ^ t ^ _xtime(a1 ^ a2)
            out[i + 2] = a2 ^ t ^ _xtime(a2 ^ a3)
            out[i + 3] = a3 ^ t ^ _xtime(a3 ^ a0)
        rk = round_keys[rnd]
        state = [out[i] ^ rk[i] for i in range(16)]
    # final round: no MixColumns
    state = [_SBOX[b] for b in state]
    state = [state[row + 4 * ((col + row) % 4)] for col in range(4) for row in range(4)]
    rk = round_keys[14]
    return bytes(state[i] ^ rk[i] for i in range(16))


# ---------------------------------------------------------------- GCM

_REDUCTION = 0xE1000000000000000000000000000000


def _gf_mul(x: int, y: int) -> int:
    z = 0
    v = y
    for i in range(127, -1, -1):
        if (x >> i) & 1:
            z ^= v
        if v & 1:
            v = (v >> 1) ^ _REDUCTION
        else:
            v >>= 1
    return z


def _ghash(h: int, aad: bytes, ciphertext: bytes) -> int:
    def feed(y: int, data: bytes) -> int:
        for off in range(0, len(data), 16):
            chunk = data[off:off + 16]
            if len(chunk) < 16:
                chunk = chunk + b"\x00" * (16 - len(chunk))
            y = _gf_mul(y ^ int.from_bytes(chunk, "big"), h)
        return y

    y = feed(0, aad)
    y = feed(y, ciphertext)
    lengths = (len(aad) * 8).to_bytes(8, "big") + (len(ciphertext) * 8).to_bytes(8, "big")
    return _gf_mul(y ^ int.from_bytes(lengths, "big"), h)


def _gctr(key_bytes: bytes, round_keys: list[list[int]], icb: bytes, data: bytes) -> bytes:
    out = bytearray()
    counter = bytearray(icb)
    for off in range(0, len(data), 16):
        # inc32
        n = (int.from_bytes(counter[12:16], "big") + 1) & 0xFFFFFFFF
        counter[12:16] = n.to_bytes(4, "big")
        ks = _aes_encrypt_block(bytes(counter), round_keys)
        chunk = data[off:off + 16]
        out.extend(chunk[i] ^ ks[i] for i in range(len(chunk)))
    return bytes(out)


def aes_gcm_decrypt(
    key: bytes,
    nonce: bytes,
    ciphertext: bytes,
    aad: bytes,
    tag: bytes,
) -> bytes:
    """AES-256-GCM 解密（detached tag）；认证失败抛 ValueError。"""
    if len(key) != 32 or len(nonce) != 12 or len(tag) != 16:
        raise ValueError("AES-GCM 参数长度不合法")
    rk = _expand_key_256(key)
    h = int.from_bytes(_aes_encrypt_block(b"\x00" * 16, rk), "big")
    j0 = nonce + b"\x00\x00\x00\x01"
    s = _ghash(h, aad, ciphertext)
    expected = (int.from_bytes(_aes_encrypt_block(j0, rk), "big") ^ s).to_bytes(16, "big")
    if not hmac.compare_digest(expected, tag):
        raise ValueError("integrity-error: 信封认证失败")
    return _gctr(key, rk, j0, ciphertext)


# ---------------------------------------------------------------- 信封解析


def is_envelope(value: Any) -> bool:
    """字段级信封：恰好 `$wbEncrypted=1` 与字符串 `envelope` 两个键。"""
    if not isinstance(value, dict):
        return False
    if set(value.keys()) != {_ENVELOPE_KEY, _ENVELOPE_BODY}:
        return False
    return value.get(_ENVELOPE_KEY) == 1 and isinstance(value.get(_ENVELOPE_BODY), str)


def _b64decode(text: str) -> bytes:
    return base64.b64decode(text, validate=True)


def parse_envelope(envelope_b64: str) -> dict:
    try:
        raw = _b64decode(envelope_b64)
        inner = json.loads(raw.decode("utf-8"))
    except (ValueError, UnicodeDecodeError) as exc:
        raise ValueError(f"envelope-invalid: 信封解析失败：{exc}") from exc
    if not isinstance(inner, dict):
        raise ValueError("envelope-invalid: 信封不是 JSON 对象")
    suite = inner.get("suite")
    if not isinstance(suite, int) or isinstance(suite, bool) or suite != SUPPORTED_SUITE:
        raise ValueError(f"envelope-invalid: 不支持的套件 suite={suite!r}")
    key_id = inner.get("keyId")
    if (
        not isinstance(key_id, str)
        or len(key_id) != 16
        or any(ch not in "0123456789abcdefABCDEF" for ch in key_id)
    ):
        raise ValueError(f"envelope-invalid: keyId 形态不对：{key_id!r}")

    def field_bytes(name: str) -> bytes:
        value = inner.get(name)
        if not isinstance(value, str):
            raise ValueError(f"envelope-invalid: 缺少 {name}")
        try:
            return _b64decode(value)
        except ValueError as exc:
            raise ValueError(f"envelope-invalid: {name} base64 解码失败：{exc}") from exc

    nonce = field_bytes("nonce")
    if len(nonce) != 12:
        raise ValueError(f"envelope-invalid: nonce 长度应为 12，实为 {len(nonce)}")
    auth_tag = field_bytes("authTag")
    if len(auth_tag) != 16:
        raise ValueError(f"envelope-invalid: authTag 长度应为 16，实为 {len(auth_tag)}")
    return {
        "suite": suite,
        "keyId": key_id,
        "nonce": nonce,
        "auth_tag": auth_tag,
        "ciphertext": field_bytes("ciphertext"),
    }


def _encode_length_prefixed(value: str) -> bytes:
    raw = value.encode("utf-8")
    return struct.pack(">I", len(raw)) + raw


def build_field_aad(key_id: str, suite: int = SUPPORTED_SUITE) -> bytes:
    """`framing=\"field\"` 的 54 字节 AAD（逐字节对齐客户端）。"""
    out = bytearray(AAD_DOMAIN)
    out.append(0x01)
    out.extend(_encode_length_prefixed(FORMAT_ID_FIELD))
    out.extend(_encode_length_prefixed(SCHEME_SYM_V1))
    out.extend(struct.pack(">I", suite))
    out.extend(_encode_length_prefixed(key_id))
    out.append(FRAMING_CODE_FIELD)
    out.append(0x00)  # encodeOptionalUint64(undefined)
    out.append(0x00)  # final === undefined
    return bytes(out)


def derive_protector_key(at_rest_secret_key: str) -> bytes:
    return hashlib.sha256(at_rest_secret_key.encode("utf-8")).digest()


def key_id_for(protector_key: bytes) -> str:
    return hashlib.sha256(protector_key).hexdigest()[:16]


def decrypt_field(envelope_b64: str, protector_key: bytes) -> str:
    env = parse_envelope(envelope_b64)
    derived = key_id_for(protector_key)
    if derived.lower() != env["keyId"].lower():
        raise ValueError(
            f"key-id-mismatch: 信封声明 keyId({env['keyId']}) "
            f"与密钥推出的 keyId({derived}) 不符"
        )
    aad = build_field_aad(env["keyId"], env["suite"])
    if len(aad) != FIELD_AAD_LEN:
        raise ValueError(f"envelope-invalid: AAD 长度应为 54，实为 {len(aad)}")
    try:
        plain = aes_gcm_decrypt(
            protector_key,
            env["nonce"],
            env["ciphertext"],
            aad,
            env["auth_tag"],
        )
        return plain.decode("utf-8")
    except UnicodeDecodeError as exc:
        raise ValueError(f"envelope-invalid: 明文非 UTF-8：{exc}") from exc


# ---------------------------------------------------------------- 取钥


_KEY_CACHE: dict[str, tuple[str | None, float]] = {}
_KEY_FAILURE: dict[str, tuple[str, float]] = {}
_KEY_CACHE_TTL = 3600.0  # 取钥成功/客户端缺失缓存 1 小时；偶发失败不缓存


def _client_exe() -> str:
    try:
        from . import uistate, winproc

        exe = winproc.resolve_client_exe(
            remembered=lambda: uistate.load_client_exe()
        )
        return exe or ""
    except Exception:  # noqa: BLE001 - 定位失败按未安装处理
        return ""


def _probe_output(exe: str) -> str:
    fd, tmp_path = tempfile.mkstemp(prefix="wbsync-at-rest-key-", suffix=".js")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            fh.write(_KEY_PROBE_JS)
        env = os.environ.copy()
        env["ELECTRON_RUN_AS_NODE"] = "1"
        flags = getattr(subprocess, "CREATE_NO_WINDOW", 0) if os.name == "nt" else 0
        proc = subprocess.run(
            [exe, tmp_path],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            env=env,
            timeout=PROBE_TIMEOUT,
            creationflags=flags,
        )
    except (OSError, subprocess.SubprocessError, ValueError) as exc:
        raise ValueError(f"spawn-failed: 启动客户端取密钥失败：{exc}") from exc
    finally:
        try:
            os.unlink(tmp_path)
        except OSError:
            pass
    lines = [line.strip() for line in (proc.stdout or "").splitlines() if line.strip()]
    for line in reversed(lines):
        if line.startswith("{") and line.endswith("}"):
            return line
    raise ValueError("probe-failed: 客户端未返回可用密钥")


def _fetch_key(exe: str) -> str:
    line = _probe_output(exe)
    try:
        payload = json.loads(line)
    except ValueError as exc:
        raise ValueError(f"probe-failed: 探针输出不是 JSON：{exc}") from exc
    if not isinstance(payload, dict) or payload.get("ok") is not True:
        error = payload.get("error") if isinstance(payload, dict) else "unknown"
        raise ValueError(f"probe-failed: {error}")
    key = payload.get("atRestSecretKey")
    if not isinstance(key, str) or not key:
        raise ValueError("probe-failed: 探针未返回 atRestSecretKey")
    return key


def get_secret_key() -> tuple[str, str]:
    """返回 `(atRestSecretKey, 错误原因)`。带进程级缓存。"""
    exe = _client_exe()
    if not exe:
        return "", "client-missing: 未找到 WorkBuddy 桌面客户端，无法取得解密密钥"
    if not Path(exe).is_file():
        return "", f"client-missing: WorkBuddy 客户端不存在：{exe}"
    now = time.time()
    cached = _KEY_CACHE.get(exe)
    if cached and now - cached[1] < _KEY_CACHE_TTL:
        return cached[0] or "", "" if cached[0] else "client-missing: 未找到可用密钥"
    failure = _KEY_FAILURE.get(exe)
    if failure and now - failure[1] < 5.0:
        return "", failure[0]
    try:
        key = _fetch_key(exe)
    except ValueError as exc:
        _KEY_FAILURE[exe] = (str(exc), now)
        return "", str(exc)
    _KEY_CACHE[exe] = (key, now)
    _KEY_FAILURE.pop(exe, None)
    return key, ""


def reset_cache() -> None:
    """清空取钥缓存（测试与客户端升级后调用）。"""
    _KEY_CACHE.clear()
    _KEY_FAILURE.clear()


# ---------------------------------------------------------------- 解锁


def _unlock_mapping(
    mapping: Any,
    keys: tuple[str, ...],
) -> tuple[dict, str]:
    """把 mapping 里指定键的信封替换为明文，返回 (副本, 错误原因)。

    没有信封字段时原样返回浅拷贝、错误为空。任一步失败返回原值并给出原因
    （不部分解密、不猜）。
    """
    if not isinstance(mapping, dict):
        return {}, ""
    out = dict(mapping)
    pending: list[tuple[str, str]] = []
    for key in keys:
        value = out.get(key)
        if not is_envelope(value):
            continue
        envelope_b64 = value.get(_ENVELOPE_BODY)
        if not isinstance(envelope_b64, str) or not envelope_b64:
            return dict(mapping), f"envelope-invalid: {key} 的信封字段缺失"
        try:
            env = parse_envelope(envelope_b64)
        except ValueError as exc:
            return dict(mapping), str(exc)
        pending.append((key, env["keyId"], envelope_b64))
    if not pending:
        return out, ""
    secret_key, error = get_secret_key()
    if error:
        return dict(mapping), error
    protector = derive_protector_key(secret_key)
    derived = key_id_for(protector)
    for key, declared, envelope_b64 in pending:
        if derived.lower() != declared.lower():
            return (
                dict(mapping),
                f"key-id-mismatch: 信封声明 keyId({declared}) 与密钥推出的 keyId({derived}) 不符",
            )
        try:
            out[key] = decrypt_field(envelope_b64, protector)
        except ValueError as exc:
            return dict(mapping), str(exc)
    return out, ""


def unlock_auth(auth: Any) -> tuple[dict, str]:
    """解锁 `auth` 区块的 accessToken / refreshToken 信封。"""
    return _unlock_mapping(auth, AUTH_SECRET_KEYS)


def unlock_account(account: Any) -> tuple[dict, str]:
    """解锁 `account` 区块的 nickname 信封。"""
    return _unlock_mapping(account, ACCOUNT_SECRET_KEYS)


def has_envelope(mapping: Any, keys: tuple[str, ...]) -> bool:
    return isinstance(mapping, dict) and any(is_envelope(mapping.get(k)) for k in keys)


def selftest_line() -> str:
    """只读自检：用 NIST AES-256-GCM 向量验证解密实现，不启动客户端。"""
    try:
        key = bytes(32)
        nonce = bytes(12)
        ct = bytes.fromhex("cea7403d4d606b6e074ec5d3baf39d18")
        tag = bytes.fromhex("d0d1c8a799996bf0265b98b5d48ab919")
        plain = aes_gcm_decrypt(key, nonce, ct, b"", tag)
        if plain != bytes(16):
            raise AssertionError("NIST 向量明文不符")
        if len(build_field_aad("9127dea1b44020a7")) != FIELD_AAD_LEN:
            raise AssertionError("AAD 长度不是 54")
        # 认证失败必须抛出，不能静默返回空
        try:
            aes_gcm_decrypt(key, nonce, ct, b"", bytes(16))
        except ValueError:
            pass
        else:
            raise AssertionError("错误 tag 未报错")
        return "atreast: AES-256-GCM 信封解锁就绪（NIST 向量通过）"
    except Exception as exc:  # noqa: BLE001 - 自检要把失败原因写出来
        return f"atreast: 异常（{exc}）"
