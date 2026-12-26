"""主机长期身份与当前局域网地址分离。私钥不进入移动数据库。"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from hashlib import sha256
from ipaddress import IPv4Address
import os
from pathlib import Path
import secrets
import ssl
from tempfile import TemporaryDirectory

from cryptography import x509
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import ec

if os.name == "nt":
    # 仅 Windows 主机提供当前用户的系统数据保护。
    import win32crypt
    from pywintypes import error as WindowsKeyError


def _protect(raw: bytes, *, reading: bool) -> bytes:
    if os.name != "nt":
        return raw
    try:
        if reading:
            return win32crypt.CryptUnprotectData(raw, None, None, None, 1)[1]
        return win32crypt.CryptProtectData(raw, "dotClaw mobile", None, None, None, 1)
    except WindowsKeyError as error:
        raise OSError("无法使用本机用户的私钥保护") from error


def _host_key(path: Path, *, create: bool) -> ec.EllipticCurvePrivateKey:
    if create:
        key = ec.generate_private_key(ec.SECP256R1())
        data = key.private_bytes(serialization.Encoding.DER, serialization.PrivateFormat.PKCS8,
                                 serialization.NoEncryption())
        # 不覆盖失去数据库关联的旧私钥。重建身份需要显式清理原资料。
        with os.fdopen(os.open(path, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600), "wb") as output:
            output.write(_protect(data, reading=False))
        return key
    if os.name != "nt" and path.stat().st_mode & 0o077:
        raise PermissionError("移动主机私钥权限过宽")
    loaded = serialization.load_der_private_key(_protect(path.read_bytes(), reading=True), password=None)
    if not isinstance(loaded, ec.EllipticCurvePrivateKey):
        raise ValueError("移动主机密钥类型不匹配")
    return loaded


def tls_identity(directory: Path, address: IPv4Address, expected_pin: str | None) -> tuple[ssl.SSLContext, str]:
    """按本机选择的 IP 签发短期证书，重启与更换 IP 后仍校验原公钥。"""
    directory.mkdir(parents=True, exist_ok=True)
    key = _host_key(directory / "mobile.key", create=expected_pin is None)
    public = key.public_key()
    pin = sha256(public.public_bytes(serialization.Encoding.DER,
                                     serialization.PublicFormat.SubjectPublicKeyInfo)).hexdigest()
    if expected_pin is not None and pin != expected_pin:
        raise ValueError("移动主机身份发生变化")
    now = datetime.now(UTC)
    name = x509.Name([x509.NameAttribute(x509.NameOID.COMMON_NAME, "dotClaw mobile")])
    certificate = (
        x509.CertificateBuilder().subject_name(name).issuer_name(name).public_key(public)
        .serial_number(x509.random_serial_number()).not_valid_before(now - timedelta(minutes=5))
        .not_valid_after(now + timedelta(days=365))
        .add_extension(x509.SubjectAlternativeName([x509.IPAddress(address)]), critical=False)
        .add_extension(x509.BasicConstraints(ca=False, path_length=None), critical=True)
        .add_extension(x509.ExtendedKeyUsage([x509.ExtendedKeyUsageOID.SERVER_AUTH]), critical=False)
        .sign(key, hashes.SHA256())
    )
    context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    # ssl 仅接受文件路径，临时文件中的密钥也必须加密，加载结束立即清理。
    with TemporaryDirectory() as temp:
        pem = Path(temp) / "identity.pem"
        password = secrets.token_bytes(32).hex().encode("ascii")
        pem.write_bytes(certificate.public_bytes(serialization.Encoding.PEM) + key.private_bytes(
            serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8,
            serialization.BestAvailableEncryption(password)))
        context.load_cert_chain(pem, password=password)
    return context, pin
