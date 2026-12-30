"""多租户身份层（v1.0）。

三件事：
1. 用户（含 AI 身份）：无密码登录，访问码即凭证
2. 邀请码：注册的唯一入口，一次性、7 天有效
3. AI Key 托管：用户自带的模型密钥，加密存储

访问码为什么不存明文：
    旧版本把 API_TOKEN 原文写在 .env 里，靠文件权限保护。多用户之后这句话就不
    成立了——.env 只有一份，用户有几十个，一旦备份泄漏等于全部凭证泄漏。所以
    这里只存 sha256(token)，登录时先算哈希再命中唯一索引：查询是 O(1)，泄库也
    拿不到可用凭证。代价是"再显示一次"做不到，只能重置。

AI Key 为什么必须加密：
    Key 是用户的真金白银（能直接消费它的账户额度）。明文落库等于把用户的
    支付能力送给任何能读到 .db 文件的人。这里用 AES-256-GCM，主密钥在 .env，
    与数据库分离——只拿到 .db 是解不开的。GCM 同时提供完整性校验，密文被改动
    会在解密时直接失败，而不是悄悄解出错误内容。
"""

from __future__ import annotations

import base64
import hashlib
import hmac
import os
import secrets
from typing import Any

from cryptography.exceptions import InvalidTag
from cryptography.hazmat.primitives.ciphers.aead import AESGCM
from sqlalchemy import Index, Integer, String
from sqlalchemy.orm import Mapped, mapped_column

from .db import Base

# ---- 枚举 ----
USER_KINDS = ("human", "ai")
USER_ROLES = ("admin", "member")
AI_KEY_MODES = ("off", "server", "local")
INVITE_KINDS = ("user", "ai")
AI_KEY_OK = "ok"

USERNAME_MIN = 2
USERNAME_MAX = 20
INVITE_TTL_DAYS = 7

# Crockford Base32 同款字符集：去掉 I / L / O / U，人工抄写不出错
_CODE_ALPHABET = "0123456789ABCDEFGHJKMNPQRSTVWXYZ"
INVITE_LENGTH = 16          # 16 × 5 = 80 bit
_CIPHER_PREFIX = "v1:"


class User(Base):
    """用户。human = 人，ai = 用 AI 注册码注册出来的智能体身份（独立租户）。"""

    __tablename__ = "users"

    id: Mapped[str] = mapped_column(String(26), primary_key=True)
    username: Mapped[str] = mapped_column(String(32), nullable=False, unique=True)
    kind: Mapped[str] = mapped_column(String(8), nullable=False, default="human")
    role: Mapped[str] = mapped_column(String(16), nullable=False, default="member")

    # 访问码：只存哈希 + 前 6 位提示（运维台显示 "a1b2c3…" 方便辨认是哪台设备）
    token_hash: Mapped[str] = mapped_column(String(64), nullable=False, unique=True)
    token_hint: Mapped[str] = mapped_column(String(8), nullable=False, default="")

    # ---- 该用户自己的 AI 通道（v1.0）：填了才走真模型，没填走本地模拟 ----
    ai_key_mode: Mapped[str] = mapped_column(String(8), nullable=False, default="off")
    ai_key_cipher: Mapped[str | None] = mapped_column(String(1200), nullable=True)
    ai_base_url: Mapped[str | None] = mapped_column(String(300), nullable=True)
    ai_model_name: Mapped[str | None] = mapped_column(String(100), nullable=True)
    ai_key_status: Mapped[str | None] = mapped_column(String(64), nullable=True)
    ai_key_checked_at: Mapped[str | None] = mapped_column(String(32), nullable=True)

    disabled: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    note: Mapped[str | None] = mapped_column(String(200), nullable=True)
    created_at: Mapped[str] = mapped_column(String(32), nullable=False)
    updated_at: Mapped[str] = mapped_column(String(32), nullable=False)
    last_seen_at: Mapped[str | None] = mapped_column(String(32), nullable=True)

    __table_args__ = (
        Index("idx_users_kind", "kind"),
        Index("idx_users_token", "token_hash"),
    )

    @property
    def is_ai(self) -> bool:
        return self.kind == "ai"

    @property
    def is_admin(self) -> bool:
        return self.role == "admin"


class InviteCode(Base):
    """邀请码。一次性，用掉即写 used_by / used_at。"""

    __tablename__ = "invite_codes"

    code: Mapped[str] = mapped_column(String(24), primary_key=True)
    kind: Mapped[str] = mapped_column(String(8), nullable=False, default="user")
    note: Mapped[str] = mapped_column(String(100), nullable=False, default="")
    created_at: Mapped[str] = mapped_column(String(32), nullable=False)
    expires_at: Mapped[str] = mapped_column(String(32), nullable=False)
    used_by: Mapped[str | None] = mapped_column(String(26), nullable=True)
    used_at: Mapped[str | None] = mapped_column(String(32), nullable=True)

    __table_args__ = (Index("idx_invite_used", "used_by"),)


# ---------------------------------------------------------------- 凭证生成
def new_access_token() -> str:
    """32 字节 → 64 位十六进制。与旧版 API_TOKEN 同强度（256 bit）。"""
    return secrets.token_hex(32)


def hash_token(raw: str) -> str:
    """访问码不能直接进数据库索引比较，先做固定长度哈希。

    用 sha256 而不是 scrypt/bcrypt：这是高熵随机串（256 bit），不存在字典攻击面，
    慢哈希只会让每个请求都多花几十毫秒。慢哈希是给人类密码用的。
    """
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()


def token_hint(raw: str) -> str:
    return raw[:6] if raw else ""


def token_matches(raw: str, stored_hash: str) -> bool:
    """恒定时间比较，防时序攻击。"""
    return hmac.compare_digest(hash_token(raw), stored_hash)


def new_invite_code() -> str:
    """16 位 base32，80 bit。分组展示（XXXX-XXXX-XXXX-XXXX）由打印层负责。"""
    return "".join(secrets.choice(_CODE_ALPHABET) for _ in range(INVITE_LENGTH))


def format_invite_code(code: str) -> str:
    """给终端看的形态：XXXX-XXXX-XXXX-XXXX。"""
    clean = code.replace("-", "").upper()
    return "-".join(clean[i : i + 4] for i in range(0, len(clean), 4))


def normalize_invite_code(raw: str) -> str:
    """用户输入容错：去空格、去连字符、转大写。"""
    return (raw or "").replace("-", "").replace(" ", "").upper()


def new_ops_password() -> str:
    """运维台密码：20 位 base32（100 bit），可手抄。"""
    return "".join(secrets.choice(_CODE_ALPHABET) for _ in range(20))


# ---------------------------------------------------------------- 运维台密码
# 与访问码不同，运维台密码是人手抄/人脑记的，熵远低于 256 bit，
# 所以要慢哈希（scrypt）扛离线爆破。
_SCRYPT_N = 2**14
_SCRYPT_R = 8
_SCRYPT_P = 1


def hash_password(plain: str) -> str:
    """scrypt 加盐哈希，格式 scrypt$N$r$p$salt_hex$hash_hex。"""
    if not plain:
        return ""
    salt = os.urandom(16)
    dk = hashlib.scrypt(
        plain.encode("utf-8"), salt=salt, n=_SCRYPT_N, r=_SCRYPT_R, p=_SCRYPT_P, dklen=32
    )
    return f"scrypt${_SCRYPT_N}${_SCRYPT_R}${_SCRYPT_P}${salt.hex()}${dk.hex()}"


def verify_password(plain: str, stored: str) -> bool:
    """恒定时间比较。格式不认识一律 False（宁可让运维重置，也不要放行）。"""
    if not plain or not stored or not stored.startswith("scrypt$"):
        return False
    try:
        _, n, r, p, salt_hex, hash_hex = stored.split("$")
        dk = hashlib.scrypt(
            plain.encode("utf-8"),
            salt=bytes.fromhex(salt_hex),
            n=int(n), r=int(r), p=int(p), dklen=len(hash_hex) // 2,
        )
    except (ValueError, TypeError):
        return False
    return hmac.compare_digest(dk.hex(), hash_hex)


# ---------------------------------------------------------------- AI Key 加解密
def _master_key(secret: str) -> bytes:
    if not secret:
        raise ValueError("缺少 AI_KEY_SECRET，无法加解密用户密钥")
    return hashlib.sha256(secret.encode("utf-8")).digest()


def encrypt_secret(plain: str, *, master: str) -> str:
    """AES-256-GCM。输出 v1:base64(nonce(12) + ciphertext+tag)。"""
    if not plain:
        return ""
    nonce = os.urandom(12)
    blob = AESGCM(_master_key(master)).encrypt(nonce, plain.encode("utf-8"), None)
    return _CIPHER_PREFIX + base64.b64encode(nonce + blob).decode("ascii")


def decrypt_secret(cipher: str, *, master: str) -> str:
    """解不开一律返回空串：宁可让该用户退回模拟模式，也不要让服务 500。"""
    if not cipher or not cipher.startswith(_CIPHER_PREFIX):
        return ""
    try:
        raw = base64.b64decode(cipher[len(_CIPHER_PREFIX) :])
        return AESGCM(_master_key(master)).decrypt(raw[:12], raw[12:], None).decode("utf-8")
    except (InvalidTag, ValueError, KeyError):
        return ""


def mask_secret(value: str) -> str:
    """展示用：sk-abcd…wxyz。太短就整体打码。"""
    if not value:
        return ""
    if len(value) <= 10:
        return "***"
    return f"{value[:6]}…{value[-4:]}"


# ---------------------------------------------------------------- 用户名校验
def validate_username(name: str) -> tuple[bool, str]:
    """2–20 字符，字母/数字/下划线/中文，不能纯数字（避免和访问码混淆）。"""
    value = (name or "").strip()
    if not (USERNAME_MIN <= len(value) <= USERNAME_MAX):
        return False, f"用户名需 {USERNAME_MIN}–{USERNAME_MAX} 个字符"
    if value.isdigit():
        return False, "用户名不能全是数字"
    for ch in value:
        if ch.isalnum() or ch in ("_", "-"):
            continue
        if "\u4e00" <= ch <= "\u9fff":
            continue
        return False, "用户名只能包含中英文、数字、下划线和短横线"
    if value.lower() in {"admin", "root", "system", "owner", "null", "undefined"}:
        return False, "这个用户名是保留字，换一个"
    return True, ""


def user_brief(user: Any) -> dict[str, Any]:
    """对外视图：绝不返回 token_hash。"""
    return {
        "id": user.id,
        "username": user.username,
        "kind": user.kind,
        "role": user.role,
        "disabled": bool(user.disabled),
        "has_ai_key": bool(user.ai_key_cipher) or user.ai_key_mode == "local",
        "ai_key_mode": user.ai_key_mode,
        "ai_key_status": user.ai_key_status,
        "created_at": user.created_at,
        "last_seen_at": user.last_seen_at,
    }
