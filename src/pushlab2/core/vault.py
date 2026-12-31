"""本地 AES-256-GCM 凭据保险库与只读 Windows DPAPI 兼容工具。

安全原则：
- 密钥对象统一使用 ``RedactedSecret`` 包装，``str()`` / ``repr()`` 恒返回 ``<REDACTED>``；
- ``data/vault.enc`` 使用 AES-256-GCM 信封加密，主密钥来自 ``PUSHLAB2_MASTER_KEY`` 或 DPAPI 封装文件；
- 提供只读 ``unprotect_pushlab_dpapi_file`` 兼容旧版 PushLab DPAPI 密钥文件，供迁移器复用。
"""

from __future__ import annotations

import base64
import ctypes
from ctypes import wintypes
import hmac
import json
import os
from pathlib import Path
import secrets
import tempfile
import threading
from typing import Callable, Iterable

from cryptography.hazmat.primitives.ciphers.aead import AESGCM

from pushlab2.core.errors import VaultError

REDACTED_PLACEHOLDER = "<REDACTED>"

_VAULT_MAGIC = b"PL2V\x01\x00"
_NONCE_SIZE = 12
_KEY_SIZE = 32
_MASTER_KEY_ENV = "PUSHLAB2_MASTER_KEY"

# 旧版 PushLab DPAPI 密钥文件常量（与 PushLab/webui/credentials.py 对齐）
LEGACY_PUSHLAB_DPAPI_MAGIC = b"PushLab-DPAPI\x01\x00"
LEGACY_PUSHLAB_DPAPI_ENTROPY = b"PushLab current-user API credentials v1"
LEGACY_PUSHLAB_MAX_FILE_BYTES = 65536
_CRYPTPROTECT_UI_FORBIDDEN = 0x1


class RedactedSecret:
    """不可隐式泄露的敏感值容器。"""

    __slots__ = ("_value",)

    def __init__(self, value: str) -> None:
        if not isinstance(value, str):
            raise VaultError("密钥值必须为字符串")
        object.__setattr__(self, "_value", value)

    def reveal(self) -> str:
        """显式解封获取明文字符串。仅在构造外部请求头等受控边界调用。"""
        return self._value

    def is_empty(self) -> bool:
        return not self._value.strip()

    def __bool__(self) -> bool:
        return bool(self._value)

    def __str__(self) -> str:
        return REDACTED_PLACEHOLDER

    def __repr__(self) -> str:
        return f"RedactedSecret({REDACTED_PLACEHOLDER})"

    def __format__(self, format_spec: str) -> str:
        return REDACTED_PLACEHOLDER

    def __eq__(self, other: object) -> bool:
        if isinstance(other, RedactedSecret):
            return hmac.compare_digest(self._value.encode("utf-8"), other._value.encode("utf-8"))
        return False

    def __hash__(self) -> int:
        raise TypeError("RedactedSecret 不可哈希")

    def __setattr__(self, name: str, value: object) -> None:
        raise AttributeError("RedactedSecret 为不可变对象")


def redact_text(text: str, secret_values: Iterable[str | RedactedSecret]) -> str:
    """从日志/异常文本中移除已知敏感明文。"""
    result = text
    for item in secret_values:
        raw = item.reveal() if isinstance(item, RedactedSecret) else item
        if raw and len(raw) >= 4:
            result = result.replace(raw, REDACTED_PLACEHOLDER)
    return result


def _dpapi_crypt(raw: bytes, *, decrypt: bool, entropy: bytes | None = None) -> bytes:
    if os.name != "nt":
        raise VaultError("Windows DPAPI 仅在 Windows 环境下可用")
    if not isinstance(raw, bytes) or not raw:
        raise VaultError("DPAPI 输入字节为空或格式无效")

    class _DataBlob(ctypes.Structure):
        _fields_ = [("cbData", wintypes.DWORD), ("pbData", ctypes.POINTER(ctypes.c_ubyte))]

    crypt32 = ctypes.WinDLL("crypt32", use_last_error=True)
    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    kernel32.LocalFree.argtypes = [ctypes.c_void_p]
    kernel32.LocalFree.restype = ctypes.c_void_p

    in_buf = ctypes.create_string_buffer(raw, len(raw))
    in_blob = _DataBlob(len(raw), ctypes.cast(in_buf, ctypes.POINTER(ctypes.c_ubyte)))

    entropy_ref = None
    entropy_buf = None
    if entropy:
        entropy_buf = ctypes.create_string_buffer(entropy, len(entropy))
        entropy_blob = _DataBlob(len(entropy), ctypes.cast(entropy_buf, ctypes.POINTER(ctypes.c_ubyte)))
        entropy_ref = ctypes.byref(entropy_blob)

    out_blob = _DataBlob()
    func = crypt32.CryptUnprotectData if decrypt else crypt32.CryptProtectData
    func.argtypes = [
        ctypes.POINTER(_DataBlob),
        ctypes.c_void_p,
        ctypes.POINTER(_DataBlob) if entropy_ref is not None else ctypes.c_void_p,
        ctypes.c_void_p,
        ctypes.c_void_p,
        wintypes.DWORD,
        ctypes.POINTER(_DataBlob),
    ]
    func.restype = wintypes.BOOL

    ok = func(
        ctypes.byref(in_blob),
        None,
        entropy_ref,
        None,
        None,
        _CRYPTPROTECT_UI_FORBIDDEN,
        ctypes.byref(out_blob),
    )
    if not ok:
        raise VaultError("Windows 用户 DPAPI 加解密失败；请核对当前用户及密钥文件")
    try:
        return ctypes.string_at(out_blob.pbData, out_blob.cbData)
    finally:
        kernel32.LocalFree(ctypes.cast(out_blob.pbData, ctypes.c_void_p))


def dpapi_protect(data: bytes, entropy: bytes | None = None) -> bytes:
    """使用当前 Windows 用户 DPAPI 加密字节（UI_FORBIDDEN，禁止 LOCAL_MACHINE）。"""
    return _dpapi_crypt(data, decrypt=False, entropy=entropy)


def dpapi_unprotect(data: bytes, entropy: bytes | None = None) -> bytes:
    """使用当前 Windows 用户 DPAPI 解密字节（只读）。"""
    return _dpapi_crypt(data, decrypt=True, entropy=entropy)


def unprotect_pushlab_dpapi_file(
    path: Path | str,
    *,
    unprotector: Callable[[bytes, bytes | None], bytes] | None = None,
) -> dict[str, RedactedSecret]:
    """只读解密旧版 PushLab DPAPI 凭据文件，返回脱敏 ``RedactedSecret`` 映射。

    格式对齐旧版 ``PushLab/webui/credentials.py``：
    - 头部 Magic: ``b"PushLab-DPAPI\\x01\\x00"``
    - Entropy: ``b"PushLab current-user API credentials v1"``
    - JSON 结构: ``{"version": 1, "keys": {"text": "...", "image": "..."}}``
    """
    target = Path(path).expanduser().resolve()
    if not target.exists():
        raise VaultError(f"旧版凭据文件不存在: {target}")
    try:
        if target.stat().st_size > LEGACY_PUSHLAB_MAX_FILE_BYTES:
            raise VaultError("旧版凭据文件超出安全体积上限")
        raw = target.read_bytes()
        if not raw.startswith(LEGACY_PUSHLAB_DPAPI_MAGIC) or len(raw) <= len(LEGACY_PUSHLAB_DPAPI_MAGIC):
            raise VaultError("旧版凭据文件 Magic 头无效")
        decrypt_fn = unprotector if unprotector is not None else dpapi_unprotect
        plaintext = decrypt_fn(raw[len(LEGACY_PUSHLAB_DPAPI_MAGIC) :], LEGACY_PUSHLAB_DPAPI_ENTROPY)
        if not isinstance(plaintext, bytes) or len(plaintext) > LEGACY_PUSHLAB_MAX_FILE_BYTES:
            raise VaultError("旧版凭据解密结果无效")
        document = json.loads(plaintext.decode("utf-8"))
        if not isinstance(document, dict) or document.get("version") != 1:
            raise VaultError("旧版凭据文件版本不受支持")
        keys_obj = document.get("keys")
        if not isinstance(keys_obj, dict) or set(keys_obj) != {"text", "image"}:
            raise VaultError("旧版凭据快照结构无效")
        result: dict[str, RedactedSecret] = {}
        for name in ("text", "image"):
            val = keys_obj[name]
            if not isinstance(val, str) or len(val) > 8192 or any(c in val for c in "\r\n\x00"):
                raise VaultError("旧版 API 密钥格式无效")
            result[name] = RedactedSecret(val.strip())
        return result
    except VaultError:
        raise
    except Exception:
        raise VaultError("旧版凭据文件解密或解析失败") from None


def _decode_master_key_env(raw_value: str) -> bytes:
    cleaned = raw_value.strip()
    if len(cleaned) == _KEY_SIZE * 2:
        try:
            key = bytes.fromhex(cleaned)
            if len(key) == _KEY_SIZE:
                return key
        except ValueError:
            pass
    try:
        key = base64.urlsafe_b64decode(cleaned + "=" * (-len(cleaned) % 4))
    except Exception:
        raise VaultError(f"环境变量 {_MASTER_KEY_ENV} 不是有效的 32 字节 hex 或 base64 密钥") from None
    if len(key) != _KEY_SIZE:
        raise VaultError(f"环境变量 {_MASTER_KEY_ENV} 解码后必须恰好为 32 字节")
    return key


def _atomic_write_bytes(path: Path, payload: bytes, *, restrict_mode: bool = False) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp_path: Path | None = None
    try:
        with tempfile.NamedTemporaryFile(
            prefix=f".{path.name}-", suffix=".tmp", dir=path.parent, delete=False
        ) as fh:
            tmp_path = Path(fh.name)
            fh.write(payload)
            fh.flush()
            os.fsync(fh.fileno())
        if restrict_mode and os.name != "nt":
            os.chmod(tmp_path, 0o600)
        os.replace(tmp_path, path)
        tmp_path = None
    finally:
        if tmp_path is not None:
            try:
                tmp_path.unlink(missing_ok=True)
            except OSError:
                pass


class Vault:
    """基于 AES-256-GCM 的本地加密凭据保险库。"""

    def __init__(
        self,
        vault_path: Path | str = Path("data/vault.enc"),
        *,
        master_key: bytes | None = None,
        master_key_file: Path | str | None = None,
    ) -> None:
        self.vault_path = Path(vault_path).expanduser().resolve()
        default_key_name = ".master.key.dpapi" if os.name == "nt" else ".master.key"
        self.master_key_file = (
            Path(master_key_file).expanduser().resolve()
            if master_key_file is not None
            else self.vault_path.parent / default_key_name
        )
        self._explicit_master_key = master_key
        if master_key is not None and len(master_key) != _KEY_SIZE:
            raise VaultError("主密钥必须恰好为 32 字节")
        self._lock = threading.RLock()

    def _resolve_master_key(self, *, create: bool) -> bytes:
        if self._explicit_master_key is not None:
            return self._explicit_master_key
        env_key = os.environ.get(_MASTER_KEY_ENV, "").strip()
        if env_key:
            return _decode_master_key_env(env_key)

        if self.master_key_file.exists():
            raw = self.master_key_file.read_bytes()
            if os.name == "nt" and self.master_key_file.suffix == ".dpapi":
                key = dpapi_unprotect(raw, b"PushLabV2 master key v1")
            else:
                key = raw
            if len(key) != _KEY_SIZE:
                raise VaultError("本地主密钥文件长度损坏")
            return key

        if not create:
            raise VaultError("未找到可用的 Vault 主密钥")

        key = secrets.token_bytes(_KEY_SIZE)
        if os.name == "nt" and self.master_key_file.suffix == ".dpapi":
            wrapped = dpapi_protect(key, b"PushLabV2 master key v1")
            _atomic_write_bytes(self.master_key_file, wrapped, restrict_mode=False)
        else:
            _atomic_write_bytes(self.master_key_file, key, restrict_mode=True)
        return key

    def _read_all_unlocked(self) -> dict[str, str]:
        if not self.vault_path.exists():
            return {}
        raw = self.vault_path.read_bytes()
        min_len = len(_VAULT_MAGIC) + _NONCE_SIZE + 16
        if not raw.startswith(_VAULT_MAGIC) or len(raw) < min_len:
            raise VaultError("Vault 文件头或长度无效")
        nonce_start = len(_VAULT_MAGIC)
        nonce = raw[nonce_start : nonce_start + _NONCE_SIZE]
        ciphertext = raw[nonce_start + _NONCE_SIZE :]
        key = self._resolve_master_key(create=False)
        try:
            plaintext = AESGCM(key).decrypt(nonce, ciphertext, _VAULT_MAGIC)
            data = json.loads(plaintext.decode("utf-8"))
        except Exception:
            raise VaultError("Vault 解密失败：请确认主密钥与文件匹配") from None
        if not isinstance(data, dict) or data.get("version") != 1 or not isinstance(data.get("entries"), dict):
            raise VaultError("Vault 明文结构损坏")
        entries: dict[str, str] = {}
        for k, v in data["entries"].items():
            if not isinstance(k, str) or not isinstance(v, str):
                raise VaultError("Vault 条目键值必须为字符串")
            entries[k] = v
        return entries

    def _write_all_unlocked(self, entries: dict[str, str]) -> None:
        key = self._resolve_master_key(create=True)
        nonce = secrets.token_bytes(_NONCE_SIZE)
        payload = json.dumps(
            {"version": 1, "entries": entries},
            ensure_ascii=False,
            separators=(",", ":"),
            sort_keys=True,
        ).encode("utf-8")
        ciphertext = AESGCM(key).encrypt(nonce, payload, _VAULT_MAGIC)
        _atomic_write_bytes(self.vault_path, _VAULT_MAGIC + nonce + ciphertext, restrict_mode=True)

    def set(self, name: str, secret: str | RedactedSecret) -> None:
        key_name = name.strip()
        if not key_name:
            raise VaultError("Vault 键名不能为空")
        value = secret.reveal() if isinstance(secret, RedactedSecret) else secret
        if not isinstance(value, str) or any(c in value for c in "\r\n\x00"):
            raise VaultError("Vault 密钥值必须为单行有效字符串")
        with self._lock:
            entries = self._read_all_unlocked()
            entries[key_name] = value
            self._write_all_unlocked(entries)

    def get(self, name: str) -> RedactedSecret | None:
        key_name = name.strip()
        with self._lock:
            entries = self._read_all_unlocked()
            if key_name not in entries:
                return None
            return RedactedSecret(entries[key_name])

    def delete(self, name: str) -> bool:
        key_name = name.strip()
        with self._lock:
            if not self.vault_path.exists():
                return False
            entries = self._read_all_unlocked()
            if key_name not in entries:
                return False
            del entries[key_name]
            self._write_all_unlocked(entries)
            return True

    def list_keys(self) -> list[str]:
        with self._lock:
            return sorted(self._read_all_unlocked().keys())
