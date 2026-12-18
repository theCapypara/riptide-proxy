"""This module manages HTTPS for the server"""

import logging
import os
import socket
from datetime import datetime, timedelta, timezone

from cryptography import x509
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import rsa
from cryptography.x509.oid import ExtendedKeyUsageOID, NameOID
from riptide.config.files import riptide_config_dir

from riptide_proxy import LOGGER_NAME

RIPTIDE_PROXY_CONFIG_DIR = "riptide_proxy"
CA_NAME = "ca.pem"

NOT_VALID_AFTER = 364 * 24 * 60 * 60

KEY_SIZE = 2048

# Maximum length of a common name in a certificate (X.520 ub-common-name).
MAX_CN_LENGTH = 64

logger = logging.getLogger(LOGGER_NAME)


def get_config_dir():
    """Returns the proxy server configuration dir"""
    return os.path.join(riptide_config_dir(), RIPTIDE_PROXY_CONFIG_DIR)


def get_ca_path():
    """Returns the path to the SSL CA file"""
    return os.path.join(get_config_dir(), CA_NAME)


def create_keys(temp_dir, common_name):
    """
    Create wildcard certificate for the proxy base url.

    Returns the path to a PEM file containing the private key and the certificate.
    """
    ca_name = f"Riptide Proxy CA for {socket.gethostname()}"[:MAX_CN_LENGTH]
    ca_cert, ca_key = _load_or_create_ca(ca_name, get_ca_path())

    if ca_cert.not_valid_after_utc < datetime.now(timezone.utc):
        logger.warning(
            "The CA certificate had to be re-generated because "
            "it was no longer valid. You may need to re-import it, "
            "please see the documentation."
        )
        ca_cert, ca_key = _load_or_create_ca(ca_name, get_ca_path(), overwrite=True)

    return _get_wildcard_cert(temp_dir, "*." + common_name, ca_cert, ca_key)


def _load_or_create_ca(
    ca_name: str, ca_path: str, overwrite: bool = False
) -> tuple[x509.Certificate, rsa.RSAPrivateKey]:
    """Load the root CA from ca_path, or generate (and store) a new one if missing or overwrite is set."""
    os.makedirs(os.path.dirname(ca_path) or ".", exist_ok=True)

    pem = b"" if overwrite else _read_file(ca_path)
    if pem:
        try:
            return _read_pem(pem)
        except ValueError as e:
            raise ValueError(
                f"The CA file at {ca_path} could not be read ({e}). Delete it to have it re-generated."
            ) from e

    ca_key = _generate_key()
    name = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, ca_name)])
    ca_cert = (
        _cert_builder(name, name, ca_key.public_key())
        .add_extension(x509.BasicConstraints(ca=True, path_length=0), critical=True)
        .add_extension(
            x509.KeyUsage(
                digital_signature=False,
                content_commitment=False,
                key_encipherment=False,
                data_encipherment=False,
                key_agreement=False,
                key_cert_sign=True,
                crl_sign=True,
                encipher_only=False,
                decipher_only=False,
            ),
            critical=True,
        )
        .add_extension(x509.SubjectKeyIdentifier.from_public_key(ca_key.public_key()), critical=False)
        .sign(ca_key, hashes.SHA256())
    )

    _write_private_file(ca_path, _write_pem(ca_cert, ca_key))

    return ca_cert, ca_key


def _get_wildcard_cert(certs_dir: str, cert_host: str, ca_cert: x509.Certificate, ca_key: rsa.RSAPrivateKey) -> str:
    """
    Generate a wildcard certificate for cert_host, signed by the CA, and store it in certs_dir.
    Returns the path to the PEM file (key + cert).
    """
    # "*.example.com" -> "example.com", the certificate is then valid for both "example.com" and "*.example.com".
    host = cert_host
    host_parts = host.split(".", 1)
    if len(host_parts) == 2 and "." in host_parts[1]:
        host = host_parts[1]
    # Certificates can only contain ASCII host names (A-labels).
    host = ".".join(label if label == "*" else label.encode("idna").decode("ascii") for label in host.split("."))

    os.makedirs(certs_dir, exist_ok=True)
    cert_path = os.path.join(certs_dir, host.replace(":", "-")) + ".pem"

    # The common name is limited in length. It's ignored by clients in favor of the SAN anyway,
    # so if the host is too long we leave the subject empty (the SAN must then be critical).
    has_cn = len(host) <= MAX_CN_LENGTH
    subject = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, host)] if has_cn else [])

    key = _generate_key()
    cert = (
        _cert_builder(subject, ca_cert.subject, key.public_key())
        .add_extension(
            x509.SubjectAlternativeName([x509.DNSName(host), x509.DNSName("*." + host)]),
            critical=not has_cn,
        )
        .add_extension(x509.BasicConstraints(ca=False, path_length=None), critical=True)
        .add_extension(x509.ExtendedKeyUsage([ExtendedKeyUsageOID.SERVER_AUTH]), critical=False)
        .add_extension(x509.AuthorityKeyIdentifier.from_issuer_public_key(ca_key.public_key()), critical=False)
        .add_extension(x509.SubjectKeyIdentifier.from_public_key(key.public_key()), critical=False)
        .sign(ca_key, hashes.SHA256())
    )

    _write_private_file(cert_path, _write_pem(cert, key))

    return cert_path


def _generate_key() -> rsa.RSAPrivateKey:
    return rsa.generate_private_key(public_exponent=65537, key_size=KEY_SIZE)


def _cert_builder(subject: x509.Name, issuer: x509.Name, public_key: rsa.RSAPublicKey) -> x509.CertificateBuilder:
    now = datetime.now(timezone.utc).replace(microsecond=0)
    return (
        x509.CertificateBuilder()
        .serial_number(x509.random_serial_number())
        .subject_name(subject)
        .issuer_name(issuer)
        .public_key(public_key)
        .not_valid_before(now)
        .not_valid_after(now + timedelta(seconds=NOT_VALID_AFTER))
    )


def _read_file(path: str) -> bytes:
    try:
        with open(path, "rb") as f:
            return f.read()
    except FileNotFoundError:
        return b""


def _write_private_file(path: str, content: bytes) -> None:
    """Write a file that is only readable by the current user, since it contains a private key."""
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "wb") as f:
        f.write(content)
    # The mode passed to os.open only applies to newly created files.
    os.chmod(path, 0o600)


def _write_pem(cert: x509.Certificate, key: rsa.RSAPrivateKey) -> bytes:
    return key.private_bytes(
        encoding=serialization.Encoding.PEM,
        format=serialization.PrivateFormat.PKCS8,
        encryption_algorithm=serialization.NoEncryption(),
    ) + cert.public_bytes(serialization.Encoding.PEM)


def _read_pem(pem: bytes) -> tuple[x509.Certificate, rsa.RSAPrivateKey]:
    cert = x509.load_pem_x509_certificate(pem)
    key = serialization.load_pem_private_key(pem, password=None)
    if not isinstance(key, rsa.RSAPrivateKey):
        raise ValueError("unsupported private key type, only RSA is supported")
    return cert, key
