"""Reconstruct and qualify the pinned S01 Alpine OpenSSL backport."""

import argparse
from concurrent.futures import ThreadPoolExecutor
import ctypes
import errno
import hashlib
import io
import json
import os
from pathlib import Path
import re
import secrets
import shutil
import subprocess
import sys
import tarfile
from tempfile import TemporaryDirectory
from urllib.parse import urlsplit
from urllib.request import HTTPRedirectHandler, build_opener
import zlib

def require(condition, message):
    if not condition:
        raise ValueError(message)

def sha256(data):
    return hashlib.sha256(data).hexdigest()

def checked(data, pin):
    require(len(data) == pin["bytes"] and sha256(data) == pin["sha256"], "Input identity differs from pin")
    if "apkbuildSha512" in pin:
        require(hashlib.sha512(data).hexdigest() == pin["apkbuildSha512"], "Input differs from Alpine recipe")
    return data

class HTTPSOnly(HTTPRedirectHandler):
    def redirect_request(self, request, response, code, message, headers, url):
        require(urlsplit(url).scheme == "https", "Unexpected download redirect")
        return super().redirect_request(request, response, code, message, headers, url)

def download(pin):
    require(urlsplit(pin["url"]).scheme == "https" and 0 < pin["bytes"] <= 64 * 1024 * 1024,
            "Unexpected pin URL or size")
    with build_opener(HTTPSOnly()).open(pin["url"], timeout=90) as response:
        return checked(response.read(pin["bytes"] + 1), pin)

def validate_bad_input():
    for blob in (b"tampered", b""):
        try:
            checked(blob, {"bytes": 8, "sha256": sha256(b"original")})
        except ValueError:
            continue
        raise ValueError("Modified or missing input was accepted")

def command(args, **kwargs):
    return subprocess.check_output(args, text=True, stderr=subprocess.STDOUT, **kwargs).strip()

def logged(args, log, timeout=1500):
    with log.open("w") as sink:
        result = subprocess.run(args, stdout=sink, stderr=subprocess.STDOUT, timeout=timeout)
    require(result.returncode == 0, f"{log.stem} failed with exit {result.returncode}")

def apply_backports(recipe, release, patches):
    def replace(old, new):
        nonlocal recipe
        require(recipe.count(old) == 1, "Unexpected shape of the original APKBUILD")
        recipe = recipe.replace(old, new, 1)

    replace(f'pkgrel={release["alpineRelease"]}\n', f'pkgrel={release["dossiercleRelease"]}\n')
    replace('pkgdesc="Toolkit for Transport Layer Security (TLS)"',
            'pkgdesc="Toolkit for Transport Layer Security (TLS) - DossierCle Alpine 3.24 backport"')
    end_of_sources = "\tCVE-2026-107496.patch\n"
    replace(end_of_sources, end_of_sources + "".join(f'\t{patch["name"]}\n' for patch in patches))
    require(recipe.endswith('\n"\n'), "Unexpected Alpine checksum section")
    return recipe[:-2] + "".join(f'{patch["apkbuildSha512"]}  {patch["name"]}\n' for patch in patches) + '"\n'

def public_source_path(inputs, name):
    directory = inputs / "distfiles" if name.endswith((".patch", ".tar.gz")) else inputs
    return directory / name


def stage(work, dockerfile, pins):
    context = work / "context"
    (context / "archives").mkdir(parents=True)
    inputs = work / "inputs"
    distfiles = inputs / "distfiles"
    distfiles.mkdir(parents=True)
    (context / "Dockerfile").write_bytes(dockerfile)

    def stage_archive(pin):
        name = f'{pin["package"]}-{pin["version"]}.apk'
        require(re.fullmatch(r"[\w+.-]+\.apk", name), "Invalid archive name")
        (context / "archives" / name).write_bytes(download(pin))

    def stage_source(pin):
        name = pin["name"]
        require(re.fullmatch(r"[\w+.-]+", name), "Invalid source name")
        public_source_path(inputs, name).write_bytes(download(pin))

    with ThreadPoolExecutor(max_workers=6) as pool:
        list(pool.map(stage_archive, pins["archives"]))
        list(pool.map(stage_source, pins["inputs"]))
    recipe = inputs / "APKBUILD"
    patches = [pin for pin in pins["inputs"] if pin["name"] in (
        "CVE-2026-107493.patch", "CVE-2026-124709.patch")]
    require(len(patches) == 2, "Both backport inputs are required")
    original_recipe = recipe.read_text()
    recipe.write_text(apply_backports(original_recipe, pins["release"], patches))
    # The scratch stays private. Only the mounted public inputs must be
    # readable by the builder, whose UID may differ from the runner's.
    for directory in (inputs, distfiles):
        directory.chmod(0o755)
    for pin in pins["inputs"]:
        public_source_path(inputs, pin["name"]).chmod(0o644)
    listed_fixes = original_recipe.split("# secfixes:\n", 1)[1].split("\nbuild() {", 1)[0]
    proven_fixes = set(re.findall(r"(?m)^#\s+- (CVE-\d+-\d+)\s*$", listed_fixes))
    proven_fixes.update(patch["name"].removesuffix(".patch") for patch in patches)
    return context, inputs, sha256(recipe.read_bytes()), proven_fixes

def build_image(work, context, pins, suffix):
    image = pins["image"]
    require(image["reference"].endswith("@" + image["manifestDigest"]), "Unexpected builder manifest")
    logged(["docker", "pull", "--platform", pins["platform"], image["reference"]], work / "pull.log")
    require(command(["docker", "image", "inspect", "--format", "{{.Id}}", image["reference"]]) ==
            image["configDigest"], "Builder config digest differs from the pin")
    builder = "openssl-backport-" + suffix
    logged(["docker", "buildx", "create", "--name", builder, "--driver", "docker-container",
            "--driver-opt", f'image={pins["buildkit"]}'], work / "create-builder.log")
    tag = "s01-openssl-backport:" + suffix
    try:
        logged(["docker", "buildx", "build", "--builder", builder, "--platform", pins["platform"],
                "--load", "--network", "none", "--tag", tag,
                "--build-arg", f'BUILDER_IMAGE={image["reference"]}',
                "--build-arg", f'INSTALLED_DB_SHA={image["installedDatabaseSha256"]}', str(context)],
               work / "build-builder.log")
    finally:
        logged(["docker", "buildx", "rm", builder], work / "remove-builder.log")
    return tag

def check_alpine_fixes(pins, proven_fixes):
    url = pins["securityDatabase"]
    require(url == "https://secdb.alpinelinux.org/v3.24/main.json", "Unexpected advisory source")
    with build_opener(HTTPSOnly()).open(url, timeout=60) as response:
        data = response.read(8 * 1024 * 1024 + 1)
    require(len(data) <= 8 * 1024 * 1024, "Unexpected Alpine advisory table size")
    advisory = json.loads(data)
    require(advisory["distroversion"] == "v3.24", "Wrong Alpine advisory branch")
    openssl, = [row["pkg"] for row in advisory["packages"] if row["pkg"]["name"] == "openssl"]
    releases = openssl["secfixes"]
    release = pins["release"]
    local_version = f'{release["upstreamVersion"]}-r{release["dossiercleRelease"]}'
    comparisons = command(["docker", "run", "--rm", "--network", "none", "--pull", "never",
                           pins["image"]["reference"], "/bin/sh", "-ec",
                           'candidate=$1; shift; for version do apk version -t "$version" "$candidate"; done',
                           "--", local_version, *releases]).splitlines()
    require(len(comparisons) == len(releases) and set(comparisons) <= {"<", "=", ">"},
            "Cannot compare Alpine OpenSSL advisory versions")
    upstream_fixes = {fix for fixes, result in zip(releases.values(), comparisons, strict=True)
                      if result in {"<", "="} for fix in fixes}
    missing = sorted(upstream_fixes - proven_fixes)
    require(not missing, "Unproven fixes at or below the local revision: " + ", ".join(missing))
    return {"url": url, "documentSha256": sha256(data), "reviewedFixes": len(upstream_fixes),
            "sourceFixes": sorted(proven_fixes)}

def bind(source, target, readonly=True):
    return ["--mount", f"type=bind,source={source},target={target}" + (",readonly" if readonly else "")]


def check_builder_inputs(inputs, tag, pins):
    paths = [public_source_path(Path("/inputs"), pin["name"]) for pin in pins["inputs"]]
    # Keep the image's configured user and open every expected source file.
    check = 'for file do test -f "$file" && (: < "$file") || exit 1; done'
    result = subprocess.run(
        ["docker", "run", "--rm", "--network", "none", "--pull", "never",
         *bind(inputs, "/inputs"), "--entrypoint", "/bin/sh", tag, "-ec",
         check, "--", *paths],
        stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=60,
    )
    require(result.returncode == 0, "Builder cannot read the staged OpenSSL inputs")

def build_packages(work, inputs, tag, pins, label):
    output = work / label
    output.mkdir(mode=0o777)
    output.chmod(0o777)
    name = f"openssl-{label}-{secrets.token_hex(5)}"
    try:
        logged(["docker", "run", "--rm", "--name", name, "--network", "none", "--cpus", "2",
                "--pull", "never", "--hostname", "s01-openssl-backport", *bind(inputs, "/inputs"),
                *bind(output, "/output", readonly=False),
                "--env", f'SOURCE_DATE_EPOCH={pins["sourceDateEpoch"]}', tag], work / f"{label}.log",
               timeout=3600)
    finally:
        subprocess.run(["docker", "rm", "-f", name], stdout=subprocess.DEVNULL,
                       stderr=subprocess.DEVNULL, timeout=60)
    require(sorted(path.name for path in output.glob("*.apk")) == sorted(pins["packages"]),
            "Package family differs from upstream contract")
    require(len(list(output.glob("*.rsa.pub"))) == 1, "Expected one ephemeral public key")
    return output

def apk_payload(path):
    data = path.read_bytes()
    signer = zlib.decompressobj(31)
    signing_archive = signer.decompress(data, 64 * 1024)
    require(signer.eof and signer.unused_data, "Invalid APK signature section")
    with tarfile.open(fileobj=io.BytesIO(signing_archive), mode="r:") as archive:
        signatures = archive.getnames()
    require(len(signatures) == 1 and signatures[0].startswith(".SIGN."), "Unknown APK signature section")
    return signer.unused_data

def compare_packages(first, second, names):
    hashes = {}
    for name in names:
        data = apk_payload(first / name)
        require(data == apk_payload(second / name), f"Non-reproducible unsigned package payload {name}")
        hashes[name] = sha256(data)
    return hashes

def check_abi(work, tag, packages):
    script = """
set -eu
signatures() {
    readelf --wide --dyn-syms "$1" | awk '$7 != "UND" && ($5 == "GLOBAL" || $5 == "WEAK") && $6 == "DEFAULT" {print $8}' | sort -u
}
for library in libcrypto libssl; do
    signatures "/usr/lib/$library.so.3" > "/tmp/$library.baseline"
    test -s "/tmp/$library.baseline"
done
cp /packages/*.rsa.pub /etc/apk/keys/
set -- /packages/openssl-3*.apk /packages/libcrypto3-*.apk /packages/libssl3-*.apk
apk --no-network --repositories-file /dev/null verify "$@"
apk --no-network --repositories-file /dev/null add "$@"
for library in libcrypto libssl; do
    path="/usr/lib/$library.so.3"
    readelf -d "$path" | grep -F "[$library.so.3]"
    signatures "$path" > "/tmp/$library.backport"
    cmp "/tmp/$library.baseline" "/tmp/$library.backport"
    sha256sum "$path" "/tmp/$library.backport"
done
"""
    log = work / "abi.log"
    logged(["docker", "run", "--rm", "--network", "none", "--pull", "never", "--user", "0:0",
            *bind(packages, "/packages"), "--entrypoint", "/bin/sh", tag, "-ec", script], log)
    return dict((name, digest) for digest, name in re.findall(r"(?m)^([0-9a-f]{64})\s+(/\S+)$", log.read_text()))

def check_tls(work, pins, packages, apk_closure):
    script = """
set -eu
cp /packages/*.rsa.pub /etc/apk/keys/
apk --no-network --repositories-file /dev/null verify /packages/*.apk /pkgconf.apk
apk --no-network --repositories-file /dev/null add \
    /pkgconf.apk /packages/openssl-3*.apk /packages/openssl-dev-*.apk \
    /packages/openssl-libs-static-*.apk /packages/openssl-fips-*.apk \
    /packages/libssl3-*.apk /packages/libcrypto3-*.apk
for package in openssl openssl-dev openssl-libs-static openssl-fips libssl3 libcrypto3; do
    apk --no-network --repositories-file /dev/null list --installed "$package" |
        grep -F "$package-$EXPECTED_VERSION "
done
openssl list -providers | grep -F default
test -s /etc/ssl/openssl.cnf.fips
cd "$(mktemp -d)"
# Validate the module as installed, using a fixture configuration bound to its final bytes.
module=/usr/lib/ossl-modules/fips.so
openssl fipsinstall -module "$module" -out "$PWD/fipsmodule.cnf"
openssl fipsinstall -module "$module" -in "$PWD/fipsmodule.cnf" -verify
printf '%s\n' 'openssl_conf = openssl_init' ".include $PWD/fipsmodule.cnf" \
    '[openssl_init]' 'providers = provider_sect' '[provider_sect]' \
    'fips = fips_sect' 'base = base_sect' '[base_sect]' 'activate = 1' > fips-test.cnf
OPENSSL_CONF="$PWD/fips-test.cnf" openssl list -providers | grep -Fx '  fips'
openssl req -x509 -newkey rsa:2048 -nodes -subj /CN=localhost -days 1 -keyout server.key -out server.crt
openssl s_server -quiet -accept 127.0.0.1:24001 -cert server.crt -key server.key -www &
server=$!
trap 'kill "$server" 2>/dev/null || true' EXIT
for attempt in 1 2 3 4 5; do
    if printf 'GET / HTTP/1.0\r\n\r\n' | timeout 3 openssl s_client -quiet -connect 127.0.0.1:24001 -CAfile server.crt -verify_hostname localhost -verify_return_error -tls1_3 > response; then
        grep -q 'HTTP/1.0 200 ok' response
        exit 0
    fi
    sleep 1
done
exit 1
"""
    release = pins["release"]
    version = f'{release["upstreamVersion"]}-r{release["dossiercleRelease"]}'
    pkgconf, = [pin for pin in pins["archives"] if pin["package"] == "pkgconf"]
    apk = apk_closure / f'pkgconf-{pkgconf["version"]}.apk'
    logged(["docker", "run", "--rm", "--network", "none", "--pull", "never", *bind(packages, "/packages"),
            *bind(apk, "/pkgconf.apk"), "--env", f"EXPECTED_VERSION={version}",
            "--entrypoint", "/bin/sh", pins["image"]["reference"],
            "-ec", script], work / "tls.log")

def qualify(work, pins, recipe_dir, proof):
    validate_bad_input()
    context, inputs, recipe_hash, proven_fixes = stage(work, (recipe_dir / "Dockerfile").read_bytes(), pins)
    source_file = inputs / "distfiles" / f'openssl-{pins["release"]["upstreamVersion"]}.tar.gz'
    with tarfile.open(source_file, mode="r:gz") as archive:
        member = archive.getmember(f'openssl-{pins["release"]["upstreamVersion"]}/LICENSE.txt')
        require(member.isfile() and member.size < 64 * 1024, "Missing upstream licensing notice")
        proof["sourceLicenseSha256"] = sha256(archive.extractfile(member).read())
    proof["apkbuildSha256"] = recipe_hash
    tag = build_image(work, context, pins, secrets.token_hex(5))
    try:
        check_builder_inputs(inputs, tag, pins)
        proof["builderInputRead"] = "PASS"
        proof["alpineSecurity"] = check_alpine_fixes(pins, proven_fixes)
        with ThreadPoolExecutor(max_workers=2) as pool:
            builds = [pool.submit(build_packages, work, inputs, tag, pins, label)
                      for label in ("first", "second")]
            first, second = [build.result() for build in builds]
        proof["suite"] = "PASS (upstream Alpine AFALG exclusion)"
        proof["unsignedPackagePayloads"] = compare_packages(first, second, pins["packages"])
        abi = check_abi(work, tag, first)
        require(len(abi) == 4, "Missing library digest or exported symbol evidence")
        proof["elfAndSymbols"] = abi
        check_tls(work, pins, first, context / "archives")
        proof["providerFixture"] = "PASS with a freshly generated fixture configuration"
        proof["tlsFixture"] = "PASS"
    finally:
        logged(["docker", "image", "rm", tag], work / "remove-image.log")

def qualify_workflow(_args):
    recipe_dir = Path(__file__).resolve().parent
    pins_source = (recipe_dir / "pins.json").read_bytes()
    pins = json.loads(pins_source)
    head = command(["git", "rev-parse", "HEAD"])
    require(head == os.environ["HEAD_SHA"], "Checkout differs from PR head")
    runner_tmp = Path(os.environ["RUNNER_TEMP"])
    proof = {"head": head, "base": os.environ["BASE_SHA"], "tree": command(["git", "rev-parse", "HEAD^{tree}"]),
             "pinsSha256": sha256(pins_source), "dockerfileSha256": sha256((recipe_dir / "Dockerfile").read_bytes()),
             "workflowSha256": sha256(Path(".github/workflows/s01-openssl-backport.yml").read_bytes()),
             "qualifySha256": sha256(Path(__file__).read_bytes()),
             "runId": os.environ["GITHUB_RUN_ID"], "attempt": os.environ["GITHUB_RUN_ATTEMPT"],
             "sourceDateEpoch": pins["sourceDateEpoch"], "builder": pins["image"], "buildkit": pins["buildkit"],
             "release": pins["release"], "scope": "DossierCle Alpine 3.24 backport for test image qualification"}
    with TemporaryDirectory(prefix="openssl-backport-", dir=runner_tmp) as tmp:
        try:
            qualify(Path(tmp), pins, recipe_dir, proof)
            proof["status"] = "PASS"
        except (ValueError, OSError, subprocess.SubprocessError) as error:
            proof.update(status="FAIL", reason=str(error) if isinstance(error, ValueError) else type(error).__name__)
            raise
        finally:
            (runner_tmp / "s01-openssl-backport-evidence.json").write_text(json.dumps(proof, indent=2) + "\n")


PROFILES = {
    "runtime": ("libcrypto3", "libssl3"),
    "builder": ("libcrypto3", "libssl3", "openssl-dev"),
}
QUALIFIER = Path(__file__).resolve()
RECIPE_DIR = QUALIFIER.parent
REPO_ROOT = QUALIFIER.parents[3]
EXPECTED_FIELD = "opensslCanonicalPayloadSha256"


def git(args):
    return subprocess.check_output(["git", "-C", str(REPO_ROOT), *args])


def tracked_file(head, relative):
    path = REPO_ROOT / relative
    require(not relative.is_absolute() and ".." not in relative.parts, "Expected a repository-relative path")
    require(path.resolve(strict=True) == path and path.is_file(), "Expected a regular tracked file without symlinks")
    require(0 < path.stat().st_size <= 2 * 1024 * 1024, "Unexpected tracked file size")
    entry = git(["--literal-pathspecs", "ls-tree", head, "--", relative.as_posix()]).decode().rstrip("\n")
    object_meta, _, tracked_path = entry.partition("\t")
    mode, kind, object_id = object_meta.split() if object_meta else ("", "", "")
    require(kind == "blob" and mode in {"100644", "100755"} and tracked_path == relative.as_posix(),
            "Expected a file tracked in the checked-out commit")
    content = path.read_bytes()
    require(content == git(["cat-file", "blob", object_id]), "Tracked file differs from the checked-out commit")
    return content


def unique_json_pairs(pairs):
    document = dict(pairs)
    require(len(document) == len(pairs), "Duplicate JSON property")
    return document


def invalid_json_constant(value):
    raise ValueError(f"Invalid JSON constant {value}")


def consumer_pins(head, path, filenames):
    require(path.suffix == ".json", "Consumer pins must be a tracked JSON file")
    content = tracked_file(head, path)
    document = json.loads(content, object_pairs_hook=unique_json_pairs, parse_constant=invalid_json_constant)
    require(isinstance(document, dict), "Expected a JSON object for the consumer pins")
    expected = document.get(EXPECTED_FIELD)
    require(isinstance(expected, dict) and len(expected) == 9 and set(expected) == set(filenames),
            f"{EXPECTED_FIELD} must contain exactly the nine package names")
    require(all(isinstance(value, str) and re.fullmatch(r"[a-f0-9]{64}", value) for value in expected.values()),
            "Invalid canonical package SHA-256")
    return expected, sha256(content)


def ensure_new_output(output):
    require(output.is_absolute() and output.name not in {"", ".", ".."} and ".." not in output.parts,
            "Output must be a new absolute directory")
    parent = output.parent
    require(parent.resolve(strict=True) == parent and parent.is_dir(), "Output parent must be a real directory")
    require(not os.path.lexists(output), "Output destination already exists")


SIGNATURE_TAR_SIZE = 2048
SIGNATURE_GZIP_SIZE = 2071
PAX_FIELDS = b"11 ctime=0\n11 atime=0\n"


def normalize_signature(data, key_name):
    # APK v2 signs the following control member, not the gzip encoding of this tar.
    prefix = data[:16 * 1024]
    decoder = zlib.decompressobj(31)
    try:
        signature = decoder.decompress(prefix, SIGNATURE_TAR_SIZE + 1)
        require(len(signature) == SIGNATURE_TAR_SIZE and decoder.eof, "Unsupported APK signature envelope")
        pax = tarfile.TarInfo.frombuf(signature[:512], "utf-8", "strict")
        with tarfile.open(fileobj=io.BytesIO(signature), mode="r:") as archive:
            members = archive.getmembers()
    except (zlib.error, tarfile.TarError) as error:
        raise ValueError("Malformed APK signature envelope") from error
    expected = ".SIGN.RSA." + key_name
    require(len(members) == 1 and members[0].isfile() and members[0].name == expected,
            "APK signature does not match the paired public key basename")
    member = members[0]
    require(member.size == 512 and member.offset == 0 and member.offset_data == 1536,
            "Unexpected RSA-4096 signature layout")
    require(pax.type == tarfile.XHDTYPE and pax.name == "./PaxHeaders/" + expected and
            pax.size == len(PAX_FIELDS) and signature[512:1024] == PAX_FIELDS.ljust(512, b"\0"),
            "Unexpected APK signature PAX metadata")
    payload = data[len(prefix) - len(decoder.unused_data):]
    require(bool(payload), "Missing signed APK payload")
    compressor = zlib.compressobj(level=0, wbits=31)
    fixed = compressor.compress(signature) + compressor.flush()
    require(len(fixed) == SIGNATURE_GZIP_SIZE, "Unexpected stored gzip signature size")
    return fixed, payload


def package_key(packages):
    public_key, = packages.glob("*.rsa.pub")
    require(re.fullmatch(r"[a-zA-Z0-9_.-]+\.rsa\.pub", public_key.name), "Unexpected public key name")
    require(all(entry.is_file() and not entry.is_symlink() and
                (entry.suffix == ".apk" or entry == public_key) for entry in packages.iterdir()),
            "Unexpected file in the locally generated package set")
    return public_key


def normalize_packages(work, packages, expected):
    public_key = package_key(packages)
    require({entry.name for entry in packages.iterdir()} == set(expected) | {public_key.name},
            "Package set differs from the consumer pins")
    normalized = work / "normalized"
    normalized.mkdir()
    observed = {}
    for name in sorted(expected):
        signature, payload = normalize_signature((packages / name).read_bytes(), public_key.name)
        digest = sha256(payload)
        require(digest == expected[name], f"Canonical APK payload differs from the consumer pin: {name}")
        observed[name] = digest
        with (normalized / name).open("wb") as archive:
            archive.write(signature)
            archive.write(payload)
    shutil.copyfile(public_key, normalized / public_key.name)
    return normalized, observed


def verify_signatures(work, packages, tag):
    public_key = package_key(packages)
    script = """
set -eu
mkdir -m 0700 /tmp/selected-keys
cp /packages/*.rsa.pub /tmp/selected-keys/
apk --keys-dir /tmp/selected-keys --no-network --repositories-file /dev/null verify /packages/*.apk
"""
    logged(["docker", "run", "--rm", "--network", "none", "--pull", "never", "--user", "0:0",
            *bind(packages, "/packages"), "--entrypoint", "/bin/sh", tag, "-ec", script], work / "signatures.log")
    return public_key


def rename_without_replacement(source, output):
    # A normal directory rename can replace an empty target that appeared after preflight.
    libc = ctypes.CDLL(None, use_errno=True)
    rename = getattr(libc, "renameat2", None)
    require(rename is not None, "The Linux runner must support atomic no-replace rename")
    rename.argtypes = [ctypes.c_int, ctypes.c_char_p, ctypes.c_int, ctypes.c_char_p, ctypes.c_uint]
    rename.restype = ctypes.c_int
    fd = os.open(output.parent, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    try:
        if rename(fd, os.fsencode(source.name), fd, os.fsencode(output.name), 1):
            cause = ctypes.get_errno()
            if cause in {errno.EEXIST, errno.ENOTEMPTY}:
                raise ValueError("Output destination already exists")
            raise OSError(cause, os.strerror(cause), str(output))
    finally:
        os.close(fd)


def give_packages(output, packages, public_key, names, proof):
    ensure_new_output(output)
    with TemporaryDirectory(prefix=".openssl-output-", dir=output.parent) as tmp:
        staging = Path(tmp)
        for name in (*names, public_key.name):
            shutil.copyfile(packages / name, staging / name)
        (staging / "proof.json").write_text(json.dumps(proof, indent=2) + "\n")
        rename_without_replacement(staging, output)


def consume(args):
    ensure_new_output(args.output)
    head = git(["rev-parse", "HEAD"]).decode().strip()
    tree = git(["rev-parse", f"{head}^{{tree}}"]).decode().strip()
    inputs_by_name = {path.name: tracked_file(head, path.relative_to(REPO_ROOT))
                      for path in (QUALIFIER, RECIPE_DIR / "Dockerfile", RECIPE_DIR / "pins.json")}
    assets = {name: sha256(data) for name, data in inputs_by_name.items()}
    pins = json.loads(inputs_by_name["pins.json"])
    expected, expected_sha = consumer_pins(head, args.consumer_pins, pins["packages"])
    release = pins["release"]
    version = f'{release["upstreamVersion"]}-r{release["dossiercleRelease"]}'
    names = tuple(f"{package}-{version}.apk" for package in PROFILES[args.profile])
    require(set(names) <= set(expected), "Profile does not match the provider release")
    with TemporaryDirectory(prefix="openssl-consumer-", dir=os.environ["RUNNER_TEMP"]) as tmp:
        work = Path(tmp)
        context, inputs, recipe_hash, proven_fixes = stage(work, inputs_by_name["Dockerfile"], pins)
        tag = build_image(work, context, pins, secrets.token_hex(5))
        try:
            check_builder_inputs(inputs, tag, pins)
            security = check_alpine_fixes(pins, proven_fixes)
            packages = build_packages(work, inputs, tag, pins, "consumer")
            packages, observed = normalize_packages(work, packages, expected)
            public_key = verify_signatures(work, packages, tag)
        finally:
            logged(["docker", "image", "rm", tag], work / "remove-image.log")
        require(git(["rev-parse", "HEAD"]).decode().strip() == head, "Checkout changed during reconstruction")
        require(all(sha256((RECIPE_DIR / name).read_bytes()) == digest for name, digest in assets.items()),
                "Provider files changed during reconstruction")
        require(sha256(tracked_file(head, args.consumer_pins)) == expected_sha,
                "Consumer pins changed during reconstruction")
        proof = {
            "status": "PASS",
            "profile": args.profile,
            "providerHead": head,
            "providerTree": tree,
            "providerAssetsSha256": assets,
            "apkbuildSha256": recipe_hash,
            "builderInputRead": "PASS",
            "consumerPins": {"path": args.consumer_pins.as_posix(), "sha256": expected_sha},
            "release": release,
            "builder": pins["image"],
            "buildkit": pins["buildkit"],
            "sourceDateEpoch": pins["sourceDateEpoch"],
            "alpineSecurity": security,
            "signatureEnvelope": {"format": "apk-v2-stored-gzip", "bytes": SIGNATURE_GZIP_SIZE},
            "unsignedPackagePayloads": observed,
            "signedPackageSha256": {name: sha256((packages / name).read_bytes()) for name in names},
            "publicSigningKey": {"name": public_key.name, "sha256": sha256(public_key.read_bytes())},
        }
        give_packages(args.output, packages, public_key, names, proof)


def main():
    os.umask(0o077)
    parser = argparse.ArgumentParser(description=__doc__)
    modes = parser.add_subparsers(dest="mode", required=True)
    modes.add_parser("qualify", help="run the supplier PR qualification").set_defaults(handler=qualify_workflow)
    consumer = modes.add_parser("consume", help="build and verify a same-job package profile")
    consumer.add_argument("--profile", choices=PROFILES, required=True)
    consumer.add_argument("--consumer-pins", type=Path, required=True)
    consumer.add_argument("--output", type=Path, required=True)
    consumer.set_defaults(handler=consume)
    args = parser.parse_args()
    try:
        args.handler(args)
    except (ValueError, OSError, KeyError, subprocess.SubprocessError) as error:
        print(f"OpenSSL {args.mode}: {error}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
