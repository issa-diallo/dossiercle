ARG PARENT_IMAGE
FROM ${PARENT_IMAGE} AS parent

FROM parent AS verified
RUN --network=none --mount=type=bind,source=.,target=/inputs,readonly <<'SH'
set -eu
python - <<'PY'
from hashlib import sha256
import json
from pathlib import Path
from urllib.parse import urlsplit
import zlib

root = Path("/inputs")
pins = json.loads((root / "pins.json").read_bytes())
output = Path("/verified")
groups = {
    "apk": pins["alpineApks"],
    "crates": pins["crates"],
    "source": {"cryptography.tar.gz": pins["source"]},
    "wheels": {Path(urlsplit(pin["url"]).path).name: pin for pin in pins["wheels"].values()},
}
for group, entries in groups.items():
    target = output / group
    target.mkdir(parents=True)
    for filename, pin in entries.items():
        if Path(filename).name != filename:
            raise SystemExit("Invalid input filename")
        data = (root / group / filename).read_bytes()
        if len(data) != pin["bytes"] or sha256(data).hexdigest() != pin["sha256"]:
            raise SystemExit(f"Input integrity failure: {filename}")
        (target / filename).write_bytes(data)

source = root / "openssl"
target = output / "openssl"
target.mkdir()
proof = json.loads((source / "proof.json").read_bytes())
expected = set(pins["opensslBuilderApks"])
if (proof["status"] != "PASS" or proof["profile"] != "builder"
        or proof["providerAssetsSha256"] != pins["opensslProviderAssetsSha256"]
        or proof["unsignedPackagePayloads"] != pins["opensslCanonicalPayloadSha256"]
        or set(proof["signedPackageSha256"]) != expected):
    raise SystemExit("OpenSSL qualification receipt mismatch")
key_name = proof["publicSigningKey"]["name"]
if Path(key_name).name != key_name or not key_name.endswith(".rsa.pub"):
    raise SystemExit("Invalid OpenSSL signer filename")
if {entry.name for entry in source.iterdir()} != expected | {key_name, "proof.json"}:
    raise SystemExit("Unexpected OpenSSL qualification files")
key = (source / key_name).read_bytes()
if sha256(key).hexdigest() != proof["publicSigningKey"]["sha256"]:
    raise SystemExit("OpenSSL signer integrity failure")
(target / key_name).write_bytes(key)
for filename in sorted(expected):
    data = (source / filename).read_bytes()
    signature = zlib.decompressobj(31)
    signature.decompress(data[:2071], 2049)
    canonical = data[2071:]
    if (not signature.eof or signature.unused_data
            or sha256(data).hexdigest() != proof["signedPackageSha256"][filename]
            or sha256(canonical).hexdigest() != pins["opensslCanonicalPayloadSha256"][filename]):
        raise SystemExit(f"OpenSSL APK integrity failure: {filename}")
    (target / filename).write_bytes(data)
PY
apk --no-network --repositories-file /dev/null verify /verified/apk/*.apk
apk --no-network --repositories-file /dev/null --keys-dir /verified/openssl verify /verified/openssl/*.apk
SH

FROM parent AS build
ENV CARGO_BUILD_JOBS=2 CARGO_INCREMENTAL=0 CARGO_NET_OFFLINE=true PYTHONHASHSEED=0 \
    OPENSSL_NO_VENDOR=1 OPENSSL_STATIC=0 OPENSSL_DIR=/usr \
    RUSTFLAGS="--remap-path-prefix=/src=/usr/src/cryptography"
RUN --network=none --mount=type=bind,from=verified,source=/verified,target=/verified,readonly \
    --mount=type=bind,source=pins.json,target=/pins.json,readonly <<'SH'
set -eu
keys="$(mktemp -d)"
cp /etc/apk/keys/* /verified/openssl/*.rsa.pub "$keys/"
apk --no-network --repositories-file /dev/null --keys-dir "$keys" add --no-cache --scripts=no \
    /verified/apk/*.apk /verified/openssl/*.apk
test "$(rustc --version | cut -d ' ' -f 2)" = "$(python -c 'import json; print(json.load(open("/pins.json"))["rustVersion"])')"
test "$(cargo --version | cut -d ' ' -f 2)" = "$(rustc --version | cut -d ' ' -f 2)"
python -m venv /opt/wheel-tools
/opt/wheel-tools/bin/python -m pip --isolated --disable-pip-version-check install \
    --no-index --no-deps /verified/wheels/*.whl
python - <<'PY'
from hashlib import sha256
import json
from pathlib import Path
import tarfile
import tomllib

pins = json.loads(Path("/pins.json").read_bytes())
source = Path("/src")
source.mkdir()
with tarfile.open("/verified/source/cryptography.tar.gz") as archive:
    archive.extractall(source, filter="data")
project, = source.iterdir()
lock = (project / "Cargo.lock").read_bytes()
if sha256(lock).hexdigest() != pins["cargoLockSha256"]:
    raise SystemExit("Cargo.lock integrity failure")
packages = [package for package in tomllib.loads(lock.decode())["package"] if "source" in package]
checksums = {f'{p["name"]}-{p["version"]}.crate': p["checksum"] for p in packages
             if p["source"] == "registry+https://github.com/rust-lang/crates.io-index"}
if len(checksums) != len(packages) or checksums != {k: p["sha256"] for k, p in pins["crates"].items()}:
    raise SystemExit("Pinned crates differ from Cargo.lock")

vendor = source / "cargo-vendor"
vendor.mkdir()
for filename, digest in checksums.items():
    with tarfile.open(Path("/verified/crates") / filename) as archive:
        archive.extractall(vendor, filter="data")
    crate = vendor / filename.removesuffix(".crate")
    files = {path.relative_to(crate).as_posix(): sha256(path.read_bytes()).hexdigest()
             for path in crate.rglob("*") if path.is_file()}
    (crate / ".cargo-checksum.json").write_text(json.dumps({"package": digest, "files": files}, sort_keys=True))
config = project / ".cargo/config.toml"
config.parent.mkdir(exist_ok=True)
with config.open("a") as stream:
    stream.write('\n[source.crates-io]\nreplace-with = "pinned"\n[source.pinned]\ndirectory = "/src/cargo-vendor"\n')
PY
export SOURCE_DATE_EPOCH="$(python -c 'import json; print(json.load(open("/pins.json"))["sourceDateEpoch"])')"
cd /src/cryptography-50.0.2
/opt/wheel-tools/bin/maturin build --release --locked --offline --compatibility linux \
    --interpreter /opt/wheel-tools/bin/python --out /out
SH

FROM scratch AS wheel
COPY --from=build /out/ /

FROM build AS inspect
RUN --network=none <<'SH'
set -eu
mkdir /proof
python - <<'PY'
from base64 import urlsafe_b64encode
import csv
from email.parser import BytesParser
from hashlib import sha256
from io import StringIO
import json
from pathlib import Path, PurePosixPath
import re
from subprocess import check_output
from tempfile import TemporaryDirectory
from zipfile import ZipFile

wheel, = Path("/out").glob("*.whl")
if wheel.name != "cryptography-50.0.2-cp312-abi3-linux_x86_64.whl":
    raise SystemExit("Unexpected cryptography wheel tag")
with ZipFile(wheel) as archive:
    members = archive.namelist()
    if len(members) != len(set(members)) or any(PurePosixPath(name).is_absolute() or ".." in PurePosixPath(name).parts
                                                for name in members):
        raise SystemExit("Unexpected wheel file inventory")
    wheel_metadata, = (name for name in members if name.endswith(".dist-info/WHEEL"))
    tags = BytesParser().parsebytes(archive.read(wheel_metadata))
    if tags.get_all("Tag") != ["cp312-abi3-linux_x86_64"] or tags["Root-Is-Purelib"] != "false":
        raise SystemExit("Unexpected WHEEL metadata")
    metadata, = (name for name in members if name.endswith(".dist-info/METADATA"))
    parsed = BytesParser().parsebytes(archive.read(metadata))
    if (parsed["Name"], parsed["Version"]) != ("cryptography", "50.0.2"):
        raise SystemExit("Wheel distribution changed")
    record, = (name for name in members if name.endswith(".dist-info/RECORD"))
    rows = list(csv.reader(StringIO(archive.read(record).decode())))
    if len(rows) != len(members) or {row[0] for row in rows} != set(members):
        raise SystemExit("Wheel RECORD does not cover all files")
    extensions = []
    for filename, digest, size in rows:
        if filename == record:
            if digest or size:
                raise SystemExit("Unexpected RECORD self-checksum")
            continue
        content = archive.read(filename)
        if digest != "sha256=" + urlsafe_b64encode(sha256(content).digest()).decode().rstrip("=") or int(size) != len(content):
            raise SystemExit(f"Invalid RECORD member: {filename}")
        if content.startswith(b"\x7fELF"):
            extensions.append(filename)
    extension, = extensions
    if extension != "cryptography/hazmat/bindings/_rust.abi3.so":
        raise SystemExit("Unexpected bundled ELF")
    if any(PurePosixPath(name).name.startswith(("libssl", "libcrypto")) for name in members):
        raise SystemExit("OpenSSL library is bundled in the wheel")
    with TemporaryDirectory() as scratch:
        elf = Path(scratch) / "_rust.abi3.so"
        content = archive.read(extension)
        elf.write_bytes(content)
        dynamic = check_output(["readelf", "-dW", elf], text=True)
        needed = sorted(re.findall(r"\(NEEDED\).*?\[([^\]]+)\]", dynamic))
        if "RPATH" in dynamic or "RUNPATH" in dynamic or not {"libcrypto.so.3", "libssl.so.3", "libgcc_s.so.1"} <= set(needed):
            raise SystemExit("Unexpected cryptography dynamic linkage")
    notices = {name: sha256(archive.read(name)).hexdigest() for name in members if ".dist-info/licenses/" in name}
    if not notices:
        raise SystemExit("Missing cryptography license notice")
    proof = {"filename": wheel.name, "sha256": sha256(wheel.read_bytes()).hexdigest(),
             "metadataSha256": sha256(archive.read(metadata)).hexdigest(),
             "recordEntries": len(rows), "notices": notices,
             "extension": extension, "extensionSha256": sha256(content).hexdigest(),
             "needed": needed, "rpath": False}
Path("/proof/wheel.json").write_text(json.dumps(proof, sort_keys=True) + "\n")
PY
SH

FROM parent AS native
RUN --network=none --mount=type=bind,from=wheel,source=/,target=/out,readonly \
    --mount=type=bind,from=verified,source=/verified,target=/verified,readonly \
    --mount=type=bind,source=pins.json,target=/pins.json,readonly <<'SH'
set -eu
keys="$(mktemp -d)"
cp /etc/apk/keys/* /verified/openssl/*.rsa.pub "$keys/"
apk --no-network --repositories-file /dev/null --keys-dir "$keys" add --no-cache --scripts=no \
    /verified/openssl/libcrypto3-*.apk /verified/openssl/libssl3-*.apk \
    "/verified/apk/$(python -c 'import json; print(json.load(open("/pins.json"))["runtimeLibgcc"]["apk"])')"
python -m venv /opt/fixture
/opt/fixture/bin/python -m pip --isolated --disable-pip-version-check install \
    --no-index --no-deps /out/*.whl /verified/wheels/cffi-*.whl /verified/wheels/pyopenssl-*.whl \
    /verified/wheels/pycparser-*.whl /verified/wheels/typing_extensions-*.whl
/opt/fixture/bin/python -m pip --disable-pip-version-check check
mkdir /proof
/opt/fixture/bin/python - <<'PY'
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone
from hashlib import sha256
from importlib.metadata import version
import json
from pathlib import Path
import socket
import ssl
from subprocess import check_output
from tempfile import TemporaryDirectory

from OpenSSL import SSL
from cryptography import x509
from cryptography.exceptions import InvalidSignature
from cryptography.hazmat.backends.openssl.backend import backend
from cryptography.hazmat.primitives import hashes, hmac, serialization
from cryptography.hazmat.primitives.asymmetric import ed25519
from cryptography.hazmat.primitives.ciphers.aead import AESGCM

pins = json.loads(Path("/pins.json").read_bytes())
assert version("cryptography") == "50.0.2"
assert version("pyOpenSSL") == "26.4.0"
assert version("cffi") == "2.1.1"
openssl = backend.openssl_version_text()
assert openssl.startswith("OpenSSL 3.5.9 ") and SSL.SSLeay_version(SSL.SSLEAY_VERSION).decode() == openssl
assert ssl.OPENSSL_VERSION == openssl
SSL.Context(SSL.TLS_METHOD)

message = b"dossiercle synthetic fixture"
aes = AESGCM(bytes(range(32)))
nonce = bytes(range(12))
assert aes.decrypt(nonce, aes.encrypt(nonce, message, None), None) == message
mac = hmac.HMAC(bytes(range(32)), hashes.SHA256())
mac.update(message)
tag = mac.copy().finalize()
mac.verify(tag)
key = ed25519.Ed25519PrivateKey.generate()
signature = key.sign(message)
key.public_key().verify(signature, message)
try:
    key.public_key().verify(signature, message + b"!")
except InvalidSignature:
    pass
else:
    raise SystemExit("Invalid synthetic signature was accepted")

now = datetime.now(timezone.utc)
subject = x509.Name([x509.NameAttribute(x509.NameOID.COMMON_NAME, "localhost")])
cert = (x509.CertificateBuilder().subject_name(subject).issuer_name(subject).public_key(key.public_key())
        .serial_number(x509.random_serial_number()).not_valid_before(now - timedelta(minutes=1))
        .not_valid_after(now + timedelta(minutes=10))
        .add_extension(x509.SubjectAlternativeName([x509.DNSName("localhost")]), critical=False)
        .add_extension(x509.BasicConstraints(ca=True, path_length=None), critical=True)
        .sign(key, None))
certificate_pem = cert.public_bytes(serialization.Encoding.PEM)
key_pem = key.private_bytes(serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8,
                           serialization.NoEncryption())
assert x509.load_pem_x509_certificate(certificate_pem) == cert
restored_key = serialization.load_pem_private_key(key_pem, password=None)
restored_key.public_key().verify(signature, message)

with TemporaryDirectory() as scratch:
    cert_file, key_file = Path(scratch) / "cert.pem", Path(scratch) / "key.pem"
    cert_file.write_bytes(certificate_pem)
    key_file.write_bytes(key_pem)
    server_ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    server_ctx.minimum_version = ssl.TLSVersion.TLSv1_3
    server_ctx.load_cert_chain(cert_file, key_file)
    client_ctx = ssl.create_default_context(cadata=certificate_pem.decode())
    client_ctx.minimum_version = ssl.TLSVersion.TLSv1_3

    def receive(peer):
        with server_ctx.wrap_socket(peer, server_side=True) as connection:
            assert connection.version() == "TLSv1.3"
            return connection.recv(256)

    peer, client = socket.socketpair()
    with peer, client, ThreadPoolExecutor(max_workers=1) as pool:
        peer.settimeout(8)
        client.settimeout(8)
        server = pool.submit(receive, peer)
        with client_ctx.wrap_socket(client, server_hostname="localhost") as connection:
            assert connection.version() == "TLSv1.3"
            connection.sendall(message)
        assert server.result(timeout=8) == message

libgcc = pins["runtimeLibgcc"]
digests = pins["opensslElfSha256"] | {libgcc["elfPath"]: libgcc["elfSha256"]}
owners = {"libcrypto.so.3": "libcrypto3-3.5.9-r2", "libssl.so.3": "libssl3-3.5.9-r2",
          "libgcc_s.so.1": libgcc["apk"].removesuffix(".apk")}
paths = {row.split()[-1] for row in Path("/proc/self/maps").read_text().splitlines()
         if row.split()[-1].startswith("/") and Path(row.split()[-1]).name in owners}
if paths != set(digests):
    raise SystemExit("Unexpected loaded library paths")
libraries = {}
for path in sorted(paths):
    digest = sha256(Path(path).read_bytes()).hexdigest()
    owner = check_output(
        ["apk", "--no-network", "--repositories-file", "/dev/null", "info", "--who-owns", path], text=True,
    ).strip()
    expected = owners[Path(path).name]
    if digest != digests[path] or owner != f"{path} is owned by {expected}":
        raise SystemExit("Loaded ELF or APK owner mismatch")
    libraries[path] = {"sha256": digest, "package": expected}
proof = {"openssl": openssl, "libraries": libraries, "verifiedTls13": True, "aesGcm": True, "hmac": True,
         "x509AndPem": True, "invalidSignatureRejected": True, "pyOpenSSL": version("pyOpenSSL")}
Path("/proof/native.json").write_text(json.dumps(proof, sort_keys=True) + "\n")
PY
SH

FROM scratch AS qualify
COPY --from=inspect /proof/wheel.json /
COPY --from=native /proof/native.json /
