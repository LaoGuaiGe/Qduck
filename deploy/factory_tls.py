"""Create a device-specific HTTPS bundle via the system OpenSSL 3 library."""
import ctypes as C
import os
from pathlib import Path
from secrets import randbits
import ssl
import tempfile


class OpenSSL:
    def __init__(self):
        self.lib = C.CDLL('libcrypto.so.3')

    def call(self, name, output, args, *values):
        function = getattr(self.lib, name)
        function.restype = output
        function.argtypes = args
        return function(*values)


def ensure_certificate(path):
    """Generate a private key and self-signed certificate on the device once."""
    path = Path(path)
    if path.is_file():
        return
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    crypto = OpenSSL().call
    ptr, integer, char = C.c_void_p, C.c_int, C.c_char_p
    key = cert = bio = None

    def check(outcome, stage):
        if not outcome:
            raise RuntimeError('Factory HTTPS certificate: ' + stage)
        return outcome

    with tempfile.NamedTemporaryFile(dir=path.parent, prefix='.https-', delete=False) as file:
        temporary = Path(file.name)
        os.fchmod(file.fileno(), 0o600)

    try:
        key = check(crypto('EVP_PKEY_Q_keygen', ptr, (ptr, char, char),
                           None, None, b'EC', b'prime256v1'), 'key generation')
        cert = check(crypto('X509_new', ptr, ()), 'allocate certificate')
        check(crypto('X509_set_version', integer, (ptr, C.c_long), cert, 2), 'certificate version')
        serial = check(crypto('X509_get_serialNumber', ptr, (ptr,), cert), 'serial number')
        check(crypto('ASN1_INTEGER_set_uint64', integer, (ptr, C.c_uint64),
                     serial, randbits(63) | 1), 'set serial')
        # K230D may boot offline with its RTC at 1970. Validity dates use fixed UTC
        # bounds so an ordinary client clock can validate the device certificate.
        for accessor, value in [('X509_getm_notBefore', b'20200101000000Z'),
                                ('X509_getm_notAfter', b'20450101000000Z')]:
            stamp = check(crypto(accessor, ptr, (ptr,), cert), 'validity field')
            check(crypto('ASN1_TIME_set_string_X509', integer, (ptr, char), stamp, value), 'validity dates')
        subject = check(crypto('X509_get_subject_name', ptr, (ptr,), cert), 'subject')
        check(crypto('X509_NAME_add_entry_by_txt', integer, (ptr, char, integer, char, integer, integer, integer),
                     subject, b'CN', 0x1001, b'QDuck M2', -1, -1, 0), 'set subject')
        check(crypto('X509_set_issuer_name', integer, (ptr, ptr), cert, subject), 'issuer')
        check(crypto('X509_set_pubkey', integer, (ptr, ptr), cert, key), 'public key')
        for name, value in ((b'subjectAltName', b'IP:192.168.7.1,DNS:easyduck.local'),
                            (b'basicConstraints', b'critical,CA:FALSE'),
                            (b'keyUsage', b'critical,digitalSignature'),
                            (b'extendedKeyUsage', b'serverAuth')):
            nid = check(crypto('OBJ_txt2nid', integer, (char,), name), 'certificate extension id')
            extension = check(crypto('X509V3_EXT_conf_nid', ptr, (ptr, ptr, integer, char),
                                     None, None, nid, value), 'certificate extension')
            try:
                check(crypto('X509_add_ext', integer, (ptr, ptr, integer), cert, extension, -1), 'append extension')
            finally:
                crypto('X509_EXTENSION_free', None, (ptr,), extension)
        digest = check(crypto('EVP_sha256', ptr, ()), 'signature digest')
        check(crypto('X509_sign', integer, (ptr, ptr, ptr), cert, key, digest), 'sign')
        bio = check(crypto('BIO_new_file', ptr, (char, char), os.fsencode(temporary), b'wb'), 'open PEM')
        check(crypto('PEM_write_bio_X509', integer, (ptr, ptr), bio, cert), 'write certificate')
        check(crypto('PEM_write_bio_PrivateKey', integer, (ptr, ptr, ptr, ptr, integer, ptr, ptr),
                     bio, key, None, None, 0, None, None), 'write private key')
        crypto('BIO_free', integer, (ptr,), bio)
        bio = None
        ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER).load_cert_chain(temporary)
        with temporary.open('rb') as stream:
            os.fsync(stream.fileno())
        os.replace(temporary, path)
    finally:
        if bio:
            crypto('BIO_free', integer, (ptr,), bio)
        if cert:
            crypto('X509_free', None, (ptr,), cert)
        if key:
            crypto('EVP_PKEY_free', None, (ptr,), key)
        temporary.unlink(missing_ok=True)
