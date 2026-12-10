
import os
import plistlib
from hashlib import sha256
from pathlib import Path
import secrets
import shutil
import subprocess
import sys
import tempfile
import uuid

ADDRESS = os.environ.get("GPU_LEDGER_ADDRESS", "192.0.2.10")
PORT = int(os.environ.get("GPU_LEDGER_PORT", "8760"))
CERT_DAYS = int(os.environ.get("GPU_LEDGER_CERT_DAYS", "397"))
CA_NAME = os.environ.get("GPU_LEDGER_CA_NAME", "GPU Ledger Local CA")


def openssl(*args):
    subprocess.run(("/usr/bin/openssl", *args), check=True)


def apple_profile(ca_der, fingerprint):
    root_uuid = uuid.uuid5(uuid.NAMESPACE_URL, f"gpu-ledger-root:{fingerprint}")
    profile_uuid = uuid.uuid5(uuid.NAMESPACE_URL, f"gpu-ledger-profile:{fingerprint}")
    payload = {
        "PayloadCertificateFileName": "gpu-ledger-ca.cer",
        "PayloadContent": ca_der,
        "PayloadDescription": "安装 GPU 台账站点使用的根证书。安装后还需在证书信任设置中开启完全信任。",
        "PayloadDisplayName": CA_NAME,
        "PayloadIdentifier": "local.gpu-ledger.root-certificate",
        "PayloadType": "com.apple.security.root",
        "PayloadUUID": str(root_uuid),
        "PayloadVersion": 1,
    }
    return plistlib.dumps({
        "PayloadContent": [payload],
        "PayloadDescription": "安装 GPU 台账根证书并配置 Apple 设备的 TLS 信任。",
        "PayloadDisplayName": "GPU 台账根证书",
        "PayloadIdentifier": "local.gpu-ledger.trust",
        "PayloadOrganization": "GPU Ledger",
        "PayloadRemovalDisallowed": False,
        "PayloadType": "Configuration",
        "PayloadUUID": str(profile_uuid),
        "PayloadVersion": 1,
    }, fmt=plistlib.FMT_XML, sort_keys=False)


def main():
    config = Path(sys.argv[1])
    os.umask(0o077)

    with tempfile.TemporaryDirectory(prefix="gpu-ledger-cert-", dir=os.environ["XDG_RUNTIME_DIR"]) as tmp:
        work = Path(tmp)
        ca_key, ca_cert = work / "ca.key", work / "tls-ca.crt"
        ca_der = work / "gpu-ledger-ca.cer"
        key, req, cert = work / "tls.key", work / "tls.csr", work / "tls.crt"
        new_key = ("-newkey", "ec", "-pkeyopt", "ec_paramgen_curve:P-256", "-nodes", "-config", "/dev/null")
        openssl("req", "-x509", *new_key, "-keyout", ca_key, "-out", ca_cert, "-days", "1825",
                "-subj", f"/CN={CA_NAME}", "-addext", "basicConstraints=critical,CA:TRUE,pathlen:0",
                "-addext", "keyUsage=critical,keyCertSign,cRLSign",
                "-addext", "extendedKeyUsage=critical,serverAuth",
                "-addext", "authorityKeyIdentifier=keyid:always")
        openssl("x509", "-in", ca_cert, "-outform", "DER", "-out", ca_der)
        issuer = sha256(ca_der.read_bytes()).hexdigest()[:16]
        extensions = work / "extensions"
        extensions.write_text(f"subjectAltName=IP:{ADDRESS}\nbasicConstraints=critical,CA:FALSE\n"
                              "keyUsage=critical,digitalSignature\nextendedKeyUsage=serverAuth\n"
                              f"crlDistributionPoints=URI:http://{ADDRESS}:{PORT}/gpu-ledger-{issuer}.crl\n")
        openssl("req", "-new", *new_key, "-keyout", key, "-out", req, "-subj", "/CN=GPU Ledger")
        openssl("x509", "-req", "-in", req, "-out", cert, "-CA", ca_cert, "-CAkey", ca_key,
                "-set_serial", "0x" + secrets.token_hex(16), "-days", str(CERT_DAYS), "-extfile", extensions)

        index, number = work / "index.txt", work / "crlnumber"
        index.touch()
        number.write_text("01\n")
        ca_config = work / "ca.conf"
        ca_config.write_text(f"""[ca]
default_ca = ledger
[ledger]
database = {index}
crlnumber = {number}
certificate = {ca_cert}
private_key = {ca_key}
default_md = sha256
default_crl_days = {CERT_DAYS + 1}
crl_extensions = crl_ext
[crl_ext]
authorityKeyIdentifier = keyid:always
""")
        crl = work / "crl.pem"
        openssl("ca", "-gencrl", "-config", ca_config, "-out", crl)
        openssl("verify", "-x509_strict", "-crl_check", "-CRLfile", crl, "-purpose", "sslserver",
                "-verify_ip", ADDRESS, "-CAfile", ca_cert, cert)
        openssl("crl", "-in", crl, "-outform", "DER", "-out", work / "tls.crl")
        (work / "gpu-ledger-ca.mobileconfig").write_bytes(
            apple_profile(ca_der.read_bytes(), issuer))
        for name in ("tls.key", "tls.crt", "tls-ca.crt", "gpu-ledger-ca.cer",
                     "gpu-ledger-ca.mobileconfig", "tls.crl"):
            pending = config / (name + ".new")
            shutil.copyfile(work / name, pending)
            pending.replace(config / name)


if __name__ == "__main__":
    main()
