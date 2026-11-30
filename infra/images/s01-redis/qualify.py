"""Build and verify the exact S01 Redis OCI candidate."""

from collections import Counter
from datetime import datetime, timedelta, timezone
import hashlib
import io
import json
import os
from pathlib import Path, PurePosixPath
import re
import secrets
import shutil
import subprocess
import sys
import tarfile
from tempfile import TemporaryDirectory
from time import monotonic, sleep
from urllib.error import HTTPError, URLError
from urllib.parse import urlencode, urlsplit
from urllib.request import HTTPRedirectHandler, ProxyHandler, Request, build_opener

class QualificationError(Exception):
    pass

def require(condition, reason):
    if not condition:
        raise QualificationError(reason)

def sha256(data):
    return hashlib.sha256(data).hexdigest()

def verify_payload(data, limit, digest, label):
    require(0 < len(data) <= limit, f"{label}: invalid size")
    require(sha256(data) == digest.removeprefix("sha256:"), f"{label}: SHA-256 mismatch")

def verify_revision(current, expected):
    require(re.fullmatch(r"[0-9a-f]{40}", expected) and current == expected, "Checkout differs from PR head")

class HttpsRedirect(HTTPRedirectHandler):
    def redirect_request(self, request, response, code, message, headers, url):
        require(urlsplit(url).scheme == "https", "Non-HTTPS download redirect")
        redirected = super().redirect_request(request, response, code, message, headers, url)
        if redirected is not None and redirected.host != request.host:
            redirected.remove_header("Authorization")
        return redirected

def download(url, limit, headers=None):
    require(urlsplit(url).scheme == "https", "Non-HTTPS download")
    request = Request(url, headers=headers or {})
    with build_opener(HttpsRedirect()).open(request, timeout=45) as response:
        require(response.status == 200, "Unexpected download status")
        data = response.read(limit + 1)
    require(0 < len(data) <= limit, "Download exceeds its size bound")
    return data

def registry(service, repository):
    auth_host = "auth.docker.io" if service == "registry.docker.io" else "ghcr.io"
    query = urlencode({"service": service, "scope": f"repository:{repository}:pull"})
    token = json.loads(download(f"https://{auth_host}/token?{query}", 16384))["token"]
    registry_host = "registry-1.docker.io" if service == "registry.docker.io" else service
    headers = {
        "Authorization": f"Bearer {token}",
        "Accept": "application/vnd.oci.image.index.v1+json, application/vnd.oci.image.manifest.v1+json",
    }

    def read(kind, ref, limit=256 * 1024):
        return download(f"https://{registry_host}/v2/{repository}/{kind}/{ref}", limit, headers)

    return read

def run(command, reason, log, allowed=(0,)):
    with log.open("wb") as output:
        result = subprocess.run(command, stdout=output, stderr=subprocess.STDOUT, timeout=600)
    require(result.returncode in allowed, f"{reason}: process exit {result.returncode}")
    return result.returncode

def install_tool(tool, pin, target):
    data = download(pin["url"], 128 * 1024 * 1024)
    verify_payload(data, 128 * 1024 * 1024, pin["sha256"], tool)
    with tarfile.open(fileobj=io.BytesIO(data), mode="r:gz") as archive:
        members = [member for member in archive if member.name.removeprefix("./") == tool]
        require(len(members) == 1 and members[0].isfile() and 0 < members[0].size <= 256 * 1024 * 1024,
                f"{tool}: invalid executable member")
        with archive.extractfile(members[0]) as executable, target.open("xb") as output:
            shutil.copyfileobj(executable, output)
    target.chmod(0o700)

def platform_manifest(index):
    descriptors = [item for item in index["manifests"] if
                   item.get("platform", {}).get("os") == "linux"
                   and item.get("platform", {}).get("architecture") == "amd64"]
    require(len(descriptors) == 1, "Expected one Linux amd64 manifest")
    return descriptors[0]

def layout_blob(layout, descriptor, limit):
    digest, size = descriptor["digest"], descriptor["size"]
    require(re.fullmatch(r"sha256:[0-9a-f]{64}", digest) and 0 < size <= limit,
            "Invalid OCI blob descriptor")
    path = layout / "blobs" / "sha256" / digest.split(":")[1]
    require(path.is_file() and not path.is_symlink() and path.stat().st_size == size, "Invalid OCI blob")
    data = path.read_bytes()
    verify_payload(data, limit, digest, "OCI blob")
    return data

def aware_timestamp(metadata, field):
    raw = metadata.get(field)
    require(isinstance(raw, str) and raw, f"Missing Trivy DB timestamp: {field}")
    try:
        value = datetime.fromisoformat(raw)
    except ValueError as error:
        raise QualificationError(f"Invalid Trivy DB timestamp: {field}") from error
    require(value.utcoffset() is not None, f"Trivy DB timestamp lacks a timezone: {field}")
    return value

def verify_db_freshness(metadata, now, version=2):
    updated = aware_timestamp(metadata, "UpdatedAt")
    next_update = aware_timestamp(metadata, "NextUpdate")
    require(metadata["Version"] == version and timedelta(0) <= now - updated <= timedelta(hours=24)
            and now < next_update, "Invalid or stale Trivy database")

def prepare_database(trivy, cache, log, pin, directory):
    name = f"trivy-{directory}"
    java = directory == "java-db"
    schema = 1 if java else 2
    repository = f"ghcr.io/aquasecurity/{name}"
    require(pin == {"repository": repository, "tag": str(schema)}, "Unexpected Trivy database source")
    raw = registry("ghcr.io", f"aquasecurity/{name}")("manifests", pin["tag"])
    layers = json.loads(raw)["layers"]
    media = "javadb" if java else "db"
    require(len(layers) == 1 and layers[0]["mediaType"] == f"application/vnd.aquasec.trivy.{media}.layer.v1.tar+gzip",
            "Unexpected Trivy DB manifest")
    reference = f"{repository}@sha256:{sha256(raw)}"
    download = ["--java-db-repository", reference, "--download-java-db-only"] if java else [
        "--db-repository", reference, "--download-db-only",
    ]
    run(trivy + download, f"Download pinned {name} database", log)
    metadata = json.loads((cache / directory / "metadata.json").read_bytes())
    verify_db_freshness(metadata, datetime.now(timezone.utc), schema)
    return {"reference": reference, "schema": schema, "updatedAt": metadata["UpdatedAt"],
            "nextUpdate": metadata["NextUpdate"]}

def public_label(value, limit=256):
    require(isinstance(value, str) and value.isprintable() and len(value) <= limit,
            "Invalid public inventory label")
    return value

def sbom_projection(sbom):
    packages = []
    for component in sbom["components"]:
        purl = component.get("purl")
        if component.get("type") == "file" or not purl:
            continue
        require(purl.startswith("pkg:"), "Unexpected SBOM package URL")
        declarations = []
        for item in component.get("licenses", []):
            if "expression" in item:
                declarations.append({"expression": public_label(item["expression"])})
            elif "license" in item:
                declarations.append({key: public_label(item["license"][key])
                                     for key in ("id", "name") if item["license"].get(key)})
        packages.append({"name": public_label(component["name"]),
                         "version": public_label(component["version"]),
                         "purl": public_label(purl, 2048), "licenses": declarations})
    require(packages, "Missing SBOM package identities")
    return packages

def apk_inventory(packages):
    packages = sorted((p["name"], p["version"]) for p in packages if p["purl"].startswith("pkg:apk/"))
    require(packages and len(packages) == len(set(packages)), "Missing or duplicate APK inventory")
    return packages

def download_oci_blob(read, kind, descriptor, directory, limit):
    digest, size = descriptor["digest"], descriptor["size"]
    require(re.fullmatch(r"sha256:[0-9a-f]{64}", digest) and 0 < size <= limit,
            "Invalid pinned OCI descriptor")
    data = read(kind, digest, size)
    require(len(data) == size, "Pinned OCI descriptor size differs")
    verify_payload(data, size, digest, "Pinned OCI blob")
    (directory / digest.removeprefix("sha256:")).write_bytes(data)
    return data

def prepare_parent_layout(layout, pin):
    require(pin["repository"] == "library/redis", "Unexpected upstream Redis repository")
    read = registry("registry.docker.io", pin["repository"])
    index = read("manifests", pin["index"])
    verify_payload(index, 256 * 1024, pin["index"], "Parent OCI index")
    descriptor = platform_manifest(json.loads(index))
    require(descriptor["digest"] == pin["manifest"], "Parent amd64 manifest differs from pin")
    blobs = layout / "blobs" / "sha256"
    blobs.mkdir(parents=True)
    manifest = json.loads(download_oci_blob(read, "manifests", descriptor, blobs, 256 * 1024))
    config = manifest["config"]
    require(config["digest"] == pin["config"], "Parent OCI configuration differs from pin")
    parent_config = json.loads(download_oci_blob(read, "blobs", config, blobs, 256 * 1024))
    layers = manifest["layers"]
    require(0 < len(layers) <= 32 and sum(layer["size"] for layer in layers) <= 128 * 1024 * 1024,
            "Parent OCI layers exceed download bounds")
    for layer in layers:
        download_oci_blob(read, "blobs", layer, blobs, 64 * 1024 * 1024)
    (layout / "oci-layout").write_text('{"imageLayoutVersion":"1.0.0"}')
    (layout / "index.json").write_text(json.dumps({
        "schemaVersion": 2, "mediaType": "application/vnd.oci.image.index.v1+json",
        "manifests": [descriptor],
    }))
    return parent_config

PACKAGE_RECORD = "lib/apk/db/installed"
LEVELS = ("UNKNOWN", "LOW", "MEDIUM", "HIGH", "CRITICAL")
FINDING_FIELDS = {"vuln": "Vulnerabilities", "secret": "Secrets", "license": "Licenses"}

def fetch_pin(url, pin, label):
    data = download(url, pin["bytes"])
    require(len(data) == pin["bytes"], f"{label}: pinned size differs")
    verify_payload(data, pin["bytes"], pin["sha256"], label)
    return data

def make_context(context, recipe, pins):
    packages = context / "packages"
    packages.mkdir(parents=True)
    shutil.copyfile(recipe, context / "Dockerfile")
    alpine = pins["alpine"]
    require(set(alpine["packages"]) == {"libcrypto3", "libssl3"}, "Unexpected replacement packages")
    require(alpine["repository"] == "https://dl-cdn.alpinelinux.org/alpine/v3.22/main/x86_64",
            "Unexpected Alpine packages source")
    for name, pin in alpine["packages"].items():
        url = f"{alpine['repository']}/{name}-{alpine['version']}.apk"
        (packages / f"{name}.apk").write_bytes(fetch_pin(url, pin, name))
    for name, pin in (pins["opensslSources"] | pins["notices"]).items():
        fetch_pin(pin["url"], pin, name)
    secdb = download("https://secdb.alpinelinux.org/v3.22/main.json", 8 * 1024 * 1024)
    openssl = next(item["pkg"] for item in json.loads(secdb)["packages"]
                   if item["pkg"]["name"] == "openssl")
    require(alpine["advisory"] in openssl["secfixes"][alpine["version"]],
            "Pinned version does not match the Alpine security advisory")
    return f"sha256:{sha256(secdb)}"

def build_image(work, context, pins, parent_ref, label, tag, archive):
    builder = f"s01-redis-{label}-{secrets.token_hex(6)}"
    log = work / f"{label}-build.log"
    layout = work / f"{label}-oci"
    docker = ["docker", "buildx"]
    run(docker + ["create", "--name", builder, "--driver", "docker-container",
                  "--driver-opt", f"image={pins['buildkit']}"], "Create pinned builder", log)
    try:
        command = docker + [
            "build", "--builder", builder, "--platform", pins["platform"], "--no-cache",
            "--network", "none", "--provenance=false", "--sbom=false",
            "--build-arg", f"PARENT_IMAGE={parent_ref}",
            "--build-arg", f"SOURCE_DATE_EPOCH={pins['alpine']['sourceDateEpoch']}",
            "--output", f"type=oci,tar=false,rewrite-timestamp=true,dest={layout}",
            "--output", f"type=docker,name={tag},rewrite-timestamp=true,dest={archive}",
        ]
        run(command + [str(context)], f"Build Redis image ({label})", log)
    finally:
        run(docker + ["rm", builder], "Remove this run's builder", log)
    return layout

def identify_image(layout):
    index = (layout / "index.json").read_bytes()
    descriptor = platform_manifest(json.loads(index))
    image = json.loads(layout_blob(layout, descriptor, 256 * 1024))
    config = json.loads(layout_blob(layout, image["config"], 256 * 1024))
    require(len(image["layers"]) == len(config["rootfs"]["diff_ids"]), "OCI layer count differs")
    return {"index": "sha256:" + sha256(index), "manifest": descriptor["digest"],
            "config": image["config"]["digest"]}, config, image["layers"][-1]

def verify_runtime(parent, candidate):
    require((candidate["os"], candidate["architecture"]) == ("linux", "amd64"),
            "Unexpected candidate platform")
    require(parent["config"] == candidate["config"], "OCI runtime configuration changed")
    require(candidate["rootfs"]["diff_ids"][:-1] == parent["rootfs"]["diff_ids"],
            "Expected one added layer on the original root filesystem")

def verify_updated_layer(raw, alpine):
    expected = {p["library"]: p["librarySha256"] for p in alpine["packages"].values()}
    seen = set()
    with tarfile.open(fileobj=io.BytesIO(raw), mode="r|*") as archive:
        for member in archive:
            path = str(PurePosixPath(member.name))
            require(not path.endswith(".apk") and path != "var/log/apk.log",
                    "Unexpected APK or installation log in the added layer")
            if path != PACKAGE_RECORD and path not in expected:
                continue
            require(path not in seen and member.isfile() and 0 < member.size <= 8 * 1024 * 1024,
                    "Invalid installed APK record or OpenSSL library")
            seen.add(path)
            content = archive.extractfile(member).read()
            if path in expected:
                verify_payload(content, 8 * 1024 * 1024, expected[path], path)
            else:
                verify_apk_versions(content, alpine)
    require(seen == {PACKAGE_RECORD, *expected}, "Missing installed APK record or OpenSSL library")

def verify_apk_versions(content, alpine):
    installed = {}
    for record in content.decode().split("\n\n"):
        fields = {line[0]: line[2:] for line in record.splitlines() if line[1:2] == ":"}
        name = fields.get("P")
        if name in alpine["packages"]:
            require(name not in installed and fields["A"] == alpine["architecture"],
                    "Unexpected APK identity")
            installed[name] = fields["V"]
    require(installed == dict.fromkeys(alpine["packages"], alpine["version"]),
            "Unexpected installed OpenSSL revisions")

def runtime_command(*args, allow_failure=False):
    result = subprocess.run(["docker", *args], capture_output=True, timeout=150)
    require(allow_failure or result.returncode == 0, f"Docker {args[0]} failed")
    return result

def redis_ping(container):
    end = monotonic() + 25
    while monotonic() < end:
        reply = runtime_command("exec", container, "redis-cli", "PING", allow_failure=True)
        if reply.returncode == 0 and reply.stdout.strip() == b"PONG":
            return
        sleep(0.25)
    raise QualificationError("Isolated Redis health check failed")

def check_aof(image):
    volume = f"s01-redis-data-{secrets.token_hex(8)}"
    runtime_command("volume", "create", volume)
    try:
        for creating in (True, False):
            container = runtime_command(
                "create", "--pull", "never", "--network", "none",
                "--mount", f"type=volume,source={volume},target=/data", image["config"],
                "redis-server", "--appendonly", "yes", "--appendfsync", "always",
            ).stdout.decode().strip()
            try:
                runtime_command("start", container)
                redis_ping(container)
                operation = ("SET", "s01-proof", "synthetic") if creating else ("GET", "s01-proof")
                reply = runtime_command("exec", container, "redis-cli", *operation)
                require(reply.stdout.strip() == (b"OK" if creating else b"synthetic"),
                        "Redis AOF write/read proof failed")
                runtime_command("stop", "--time", "10", container)
            finally:
                runtime_command("rm", "--force", container)
    finally:
        runtime_command("volume", "rm", volume)

def verify_loaded_image(archive, identity, config):
    runtime_command("image", "load", "--input", str(archive["path"]))
    try:
        loaded, = json.loads(runtime_command("image", "inspect", archive["tag"]).stdout)
        require(loaded["Id"] == identity["config"]
                and loaded["RootFS"]["Layers"] == config["rootfs"]["diff_ids"],
                "Docker runtime image differs from the scanned OCI export")
        check_aof(identity)
    finally:
        runtime_command("image", "rm", archive["tag"])

def collect_counts(report, scanner, status, image):
    require(report["SchemaVersion"] == 2 and report["ArtifactType"] == "container_image",
            f"Invalid {scanner} report")
    require(report["Metadata"]["ImageID"] == image, f"{scanner} identified a different image")
    rows = report["Results"]
    require(isinstance(rows, list) and rows, f"Missing {scanner} image targets")
    if scanner == "vuln":
        require(any(row["Class"] == "os-pkgs" and row["Type"] == "alpine" for row in rows),
                "Trivy did not inventory Alpine")
    findings = [item for row in rows for item in row.get(FINDING_FIELDS[scanner], [])]
    require(bool(findings) == (status == 42), f"{scanner} result disagrees with its exit code")
    counts = Counter(item["Severity"] for item in findings)
    require(counts.keys() <= set(LEVELS), "Unexpected scanner severity")
    return findings, dict.fromkeys(LEVELS, 0) | counts

def scan_target(work, commands, target):
    name, layout, image = target
    log = work / f"{name}-scan.log"
    raw_sbom = work / f"{name}.cdx.json"
    run(commands["syft"] + [f"oci-dir:{layout}", "--platform", "linux/amd64", "-o", f"cyclonedx-json={raw_sbom}"],
        f"{name} Syft SBOM", log)
    sbom_bytes = raw_sbom.read_bytes()
    packages = sbom_projection(json.loads(sbom_bytes))
    result = {"sbomSha256": sha256(sbom_bytes), "sbomPackages": packages}
    for scanner in FINDING_FIELDS:
        raw = work / f"{name}-{scanner}.json"
        options = ["--scanners", scanner, "--severity", ",".join(LEVELS), "--exit-code", "42",
                   "--skip-db-update", "--skip-java-db-update", "--offline-scan", "--skip-check-update",
                   "--skip-version-check", "--disable-telemetry", "--ignorefile", "/dev/null",
                   "--format", "json", "--output", str(raw)]
        if scanner == "vuln":
            options += ["--list-all-pkgs", "--ignore-unfixed=false"]
        if scanner == "license":
            options += ["--license-full"]
        status = run(commands["trivy"] + options + ["--input", str(layout)], f"{name} {scanner} scan", log, (0, 42))
        content = raw.read_bytes()
        findings, counts = collect_counts(json.loads(content), scanner, status, image)
        entry = {"exitCode": status, "counts": counts, "reportSha256": sha256(content)}
        if scanner == "vuln":
            entry["advisories"] = sorted({finding["VulnerabilityID"] for finding in findings
                                         if re.fullmatch(r"CVE-\d{4}-\d{4,}", finding["VulnerabilityID"])})
        if scanner == "license":
            entry["licenses"] = [{"package": public_label(f["PkgName"]) if f.get("PkgName") else None,
                                  "name": public_label(f["Name"]), "severity": f["Severity"]} for f in findings]
        result[scanner] = entry
    return result

def verify_package_inventory(scans, alpine, tzdata):
    replacements = set(alpine["packages"])
    inventories = {name: dict(apk_inventory(scan["sbomPackages"])) for name, scan in scans.items()}
    for name, version in {"parent": alpine["previousVersion"], "candidate": alpine["version"]}.items():
        selected = {key: inventories[name].pop(key, None) for key in replacements}
        require(selected == dict.fromkeys(replacements, version), f"{name} SBOM lacks expected APKs")
    require(inventories["parent"] == inventories["candidate"], "Unrelated APK inventory changed")
    require(inventories["candidate"].get("tzdata") == tzdata["version"],
            "tzdata SBOM component does not match the source notice")

def require_candidate_policy(scan, advisory):
    vulnerability = scan["vuln"]
    require(not any(vulnerability["counts"][level] for level in ("HIGH", "CRITICAL"))
            and advisory not in vulnerability["advisories"],
            "Candidate has a blocking vulnerability")
    require(scan["secret"]["exitCode"] == 0, "Candidate has a secret finding")

def qualify_scans(work, proof, pins, parent_layout, candidate_layout):
    for name in ("trivy", "syft"):
        install_tool(name, pins[name], work / name)
    cache = work / "trivy-cache"
    trivy = [str(work / "trivy"), "--cache-dir", str(cache), "image"]
    proof["databases"] = {
        kind: prepare_database(trivy, cache, work / "database.log",
                               pins["trivy"]["databases"][kind], directory)
        for kind, directory in {"vulnerability": "db", "java": "java-db"}.items()
    }
    commands = {"trivy": trivy, "syft": [str(work / "syft")]}
    targets = (
        ("parent", parent_layout, pins["parent"]["config"]),
        ("candidate", candidate_layout, proof["candidate"]["config"]),
    )
    proof["scans"] = {target[0]: scan_target(work, commands, target) for target in targets}
    verify_package_inventory(proof["scans"], pins["alpine"], pins["notices"]["tzdata"])
    require_candidate_policy(proof["scans"]["candidate"], pins["alpine"]["advisory"])

def qualify(work, proof):
    pins_path = Path("infra/images/s01-redis/pins.json")
    recipe = pins_path.with_name("Dockerfile")
    pins = json.loads(pins_path.read_bytes())
    head = subprocess.check_output(["git", "rev-parse", "HEAD"], text=True).strip()
    verify_revision(head, os.environ["HEAD_SHA"])
    base = os.environ["BASE_SHA"]
    require(re.fullmatch(r"[0-9a-f]{40}", base), "Invalid PR base identity")
    require(pins["platform"] == "linux/amd64", "Unexpected build platform")
    proof.update(head=head, base=base, tree=subprocess.check_output(
        ["git", "rev-parse", "HEAD^{tree}"], text=True).strip(),
        runId=os.environ["GITHUB_RUN_ID"], attempt=os.environ["GITHUB_RUN_ATTEMPT"],
        pinsSha256=sha256(pins_path.read_bytes()), dockerfileSha256=sha256(recipe.read_bytes()),
        parent=pins["parent"], buildkit=pins["buildkit"], opensslSources=pins["opensslSources"],
        notices=pins["notices"],
        scannerPins={name: pins[name] for name in ("trivy", "syft")})
    context = work / "context"
    proof["alpineSecurityDbSha256"] = make_context(context, recipe, pins)
    parent = pins["parent"]
    parent_layout = work / "parent-oci"
    parent_config = prepare_parent_layout(parent_layout, parent)
    parent_ref = f"docker.io/{parent['repository']}:{parent['tag']}@{parent['manifest']}"
    archive = {"path": work / "runtime.tar", "tag": "s01-redis-candidate:" + secrets.token_hex(8)}
    first = build_image(work, context, pins, parent_ref, "first", archive["tag"], archive["path"])
    second = build_image(work, context, pins, parent_ref, "second", archive["tag"], work / "repeat-runtime.tar")
    identity, config, layer = identify_image(first)
    require(identity == identify_image(second)[0], "OCI identities differ between clean builds")
    proof.update(candidate=identity, cleanBuilds=2)
    verify_runtime(parent_config, config)
    verify_updated_layer(layout_blob(first, layer, 8 * 1024 * 1024), pins["alpine"])
    qualify_scans(work, proof, pins, parent_layout, first)
    verify_loaded_image(archive, identity, config)
    proof["native"] = {"health": "PASS", "aofAfterContainerRecreation": "PASS"}
    return first


def candidate():
    proof = {"scope": "Linux amd64 test candidate only",
             "redistributionReview": "Required before publishing the exact qualified OCI"}
    try:
        with TemporaryDirectory(prefix="s01-redis-", dir=os.environ["RUNNER_TEMP"]) as tmp:
            qualify(Path(tmp), proof)
        proof["status"] = "PASS"
    except QualificationError as error:
        proof.update(status="BLOCKED", reason=str(error))
    except (KeyError, OSError, ValueError, TypeError, StopIteration, tarfile.TarError,
            subprocess.SubprocessError) as error:
        proof.update(status="ERROR", reason=type(error).__name__)
    finally:
        evidence = Path(os.environ["RUNNER_TEMP"]) / "s01-redis-evidence.json"
        evidence.write_text(json.dumps(proof, indent=2) + "\n")
        print("Redis qualification:", proof["status"], proof.get("reason", ""))
    raise SystemExit(0 if proof["status"] == "PASS" else 1)


REPOSITORY_ID = 1393774761
PUBLICATION_TARGET = "ghcr.io/issa-diallo/dossiercle-s01-redis"
PACKAGE_API = "https://api.github.com/user/packages/container/dossiercle-s01-redis"
ORAS = {
    "url": "https://github.com/oras-project/oras/releases/download/v1.3.0/oras_1.3.0_linux_amd64.tar.gz",
    "sha256": "6cdc692f929100feb08aa8de584d02f7bcc30ec7d88bc2adc2054d782db57c64",
}
DATABASE_SCHEMAS = {"vulnerability": ("trivy-db", 2), "java": ("trivy-java-db", 1)}
SOURCE_KEYS = ("head", "base", "tree", "runId", "attempt", "pinsSha256", "dockerfileSha256")
REDISTRIBUTION_FIELDS = {
    "repositoryId", "manifest", "config", "noticeManifestSha256", "license",
    "reviewedBy", "reviewedAt", "visibility",
}


def valid_token(value, pattern):
    return isinstance(value, str) and re.fullmatch(pattern, value) is not None


def unique_json_object(pairs):
    result = dict(pairs)
    require(len(pairs) == len(result), "Duplicate JSON field")
    return result


def strict_json(raw, limit):
    require(0 < len(raw) <= limit, "Invalid JSON size")
    try:
        obj = json.loads(raw, object_pairs_hook=unique_json_object)
    except (ValueError, RecursionError) as error:
        raise QualificationError("Invalid JSON document") from error
    require(isinstance(obj, dict), "Expected JSON object")
    return obj


def validate_redistribution(raw, expected_hash, manifest):
    require(valid_token(manifest, r"sha256:[0-9a-f]{64}"), "Invalid requested manifest SHA-256")
    require(valid_token(expected_hash, r"[0-9a-f]{64}"), "Invalid requested receipt SHA-256")
    value = raw.encode()
    require(0 < len(value) <= 4096 and sha256(value) == expected_hash,
            "Redistribution receipt is missing or changed")
    receipt = strict_json(value, 4096)
    require(set(receipt) == REDISTRIBUTION_FIELDS, "Unexpected redistribution receipt fields")
    require(type(receipt["repositoryId"]) is int and receipt["repositoryId"] == REPOSITORY_ID
            and receipt["manifest"] == manifest and receipt["visibility"] == "private",
            "Redistribution receipt does not cover the requested private OCI")
    require(valid_token(receipt["config"], r"sha256:[0-9a-f]{64}")
            and valid_token(receipt["noticeManifestSha256"], r"[0-9a-f]{64}")
            and receipt["license"] in ("RSALv2", "SSPL-1.0")
            and valid_token(receipt["reviewedBy"], r"[A-Za-z0-9](?:[A-Za-z0-9-]{0,37}[A-Za-z0-9])?"),
            "Invalid redistribution review identity")
    require(aware_timestamp(receipt, "reviewedAt") <= datetime.now(timezone.utc),
            "Redistribution review date is in the future")
    return receipt


def validate_dispatch(environment):
    required = {
        "GITHUB_REPOSITORY": "issa-diallo/dossiercle",
        "GITHUB_REPOSITORY_ID": str(REPOSITORY_ID),
        "GITHUB_EVENT_NAME": "workflow_dispatch",
        "GITHUB_REF": "refs/heads/main",
    }
    require(all(environment.get(key) == value for key, value in required.items()),
            "Publication requires a dispatch from canonical main")
    head = environment.get("GITHUB_SHA")
    require(valid_token(head, r"[0-9a-f]{40}") and environment.get("GITHUB_WORKFLOW_SHA") == head,
            "Workflow and source commit differ")
    require(all(valid_token(environment.get(key), r"[1-9][0-9]{0,19}")
                for key in ("GITHUB_RUN_ID", "GITHUB_RUN_ATTEMPT")), "Invalid GitHub run identity")
    return head


def publication_source():
    head = validate_dispatch(os.environ)
    actual = subprocess.check_output(["git", "rev-parse", "HEAD"], text=True).strip()
    require(actual == head, "Checkout differs from trusted dispatch SHA")
    subprocess.run(["git", "diff", "--quiet", "HEAD", "--"], check=True, timeout=20)
    pins = Path("infra/images/s01-redis/pins.json")
    return {
        "head": head, "base": head,
        "tree": subprocess.check_output(["git", "rev-parse", "HEAD^{tree}"], text=True).strip(),
        "runId": os.environ["GITHUB_RUN_ID"], "attempt": os.environ["GITHUB_RUN_ATTEMPT"],
        "pinsSha256": sha256(pins.read_bytes()),
        "dockerfileSha256": sha256(pins.with_name("Dockerfile").read_bytes()),
    }


def verify_publication_proof(proof, source, receipt, receipt_hash):
    expected = source | {
        "status": "PASS", "manifest": receipt["manifest"], "config": receipt["config"],
        "redistributionSha256": receipt_hash,
    }
    require(set(proof) == set(expected) | {"databases", "index"}
            and all(proof[key] == value for key, value in expected.items())
            and valid_token(proof["index"], r"sha256:[0-9a-f]{64}"),
            "Qualification proof differs from the current source, run or approved OCI")

    databases = proof["databases"]
    require(isinstance(databases, dict) and set(databases) == set(DATABASE_SCHEMAS),
            "Missing scanner database proof")
    now = datetime.now(timezone.utc)
    for kind, (repository, schema) in DATABASE_SCHEMAS.items():
        database = databases[kind]
        require(isinstance(database, dict) and set(database) == {"schema", "reference", "updatedAt", "nextUpdate"}
                and valid_token(database["reference"], rf"ghcr\.io/aquasecurity/{repository}@sha256:[0-9a-f]{{64}}"),
                "Invalid scanner database proof")
        verify_db_freshness({
            "Version": database["schema"], "UpdatedAt": database["updatedAt"],
            "NextUpdate": database["nextUpdate"],
        }, now, schema)


def publication_inputs():
    source = publication_source()
    receipt_hash = os.environ["EXPECTED_RECEIPT_SHA256"]
    receipt = validate_redistribution(
        os.environ["REDISTRIBUTION_RECEIPT"], receipt_hash, os.environ["EXPECTED_MANIFEST"],
    )
    return source, receipt, receipt_hash


def qualify_publication(work, inputs):
    source, receipt, receipt_hash = inputs
    os.environ.update(HEAD_SHA=source["head"], BASE_SHA=source["base"])
    proof = {}
    layout = qualify(work, proof)
    compact = {key: proof[key] for key in SOURCE_KEYS} | proof["candidate"] | {
        "status": "PASS", "databases": proof["databases"], "redistributionSha256": receipt_hash,
    }
    verify_publication_proof(compact, *inputs)
    return compact, layout


def verify_transfer_blob(layout, descriptor):
    digest, size = descriptor["digest"], descriptor["size"]
    require(valid_token(digest, r"sha256:[0-9a-f]{64}")
            and type(size) is int and 0 < size <= 128 * 1024 * 1024, "Invalid OCI layer descriptor")
    path = layout / "blobs" / "sha256" / digest[7:]
    require(path.is_file() and not path.is_symlink() and path.stat().st_size == size,
            "Invalid OCI layer")
    with path.open("rb") as blob:
        require(hashlib.file_digest(blob, "sha256").hexdigest() == digest[7:], "OCI layer SHA-256 mismatch")


def verify_transfer_layout(layout, proof):
    require(not any(path.is_symlink() for path in (
        layout, layout / "blobs", layout / "blobs" / "sha256", layout / "index.json", layout / "oci-layout",
    )), "Unexpected OCI symbolic link")
    with (layout / "oci-layout").open("rb") as stream:
        require(strict_json(stream.read(1025), 1024) == {"imageLayoutVersion": "1.0.0"}, "Invalid OCI layout")
    with (layout / "index.json").open("rb") as stream:
        index_bytes = stream.read(256 * 1024 + 1)
    index = strict_json(index_bytes, 256 * 1024)
    descriptor = platform_manifest(index)
    require(index["schemaVersion"] == 2 and index["manifests"] == [descriptor]
            and descriptor["digest"] == proof["manifest"]
            and sha256(index_bytes) == proof["index"][7:], "OCI index differs from local qualification")
    manifest_bytes = layout_blob(layout, descriptor, 256 * 1024)
    manifest = strict_json(manifest_bytes, 256 * 1024)
    require(manifest["schemaVersion"] == 2 and manifest["mediaType"] == "application/vnd.oci.image.manifest.v1+json"
            and manifest["config"]["digest"] == proof["config"], "Manifest differs from qualification")
    config = json.loads(layout_blob(layout, manifest["config"], 256 * 1024))
    require((config["os"], config["architecture"]) == ("linux", "amd64"), "Unexpected OCI configuration platform")
    layers = manifest["layers"]
    require(isinstance(layers, list) and 0 < len(layers) <= 32
            and sum(layer["size"] for layer in layers) <= 512 * 1024 * 1024, "Invalid OCI layer set")
    for layer in layers:
        verify_transfer_blob(layout, layer)
    return manifest_bytes


def qualify_for_dispatch():
    inputs = publication_inputs()
    with TemporaryDirectory(prefix="s01-redis-", dir=os.environ["RUNNER_TEMP"]) as tmp:
        proof, _ = qualify_publication(Path(tmp), inputs)
    with Path(os.environ["GITHUB_OUTPUT"]).open("a", encoding="utf-8") as output:
        output.write("qualification=" + json.dumps(proof, separators=(",", ":")) + "\n")
    print("Trusted qualification:", proof["manifest"])


def previous_qualification(inputs):
    proof = strict_json(os.environ["READ_ONLY_QUALIFICATION"].encode(), 8192)
    verify_publication_proof(proof, *inputs)
    return proof


def publication_directory():
    return Path(os.environ["RUNNER_TEMP"]) / "s01-redis-publication"


def reproduce_for_dispatch():
    inputs = publication_inputs()
    previous_qualification(inputs)
    with TemporaryDirectory(prefix="s01-redis-", dir=os.environ["RUNNER_TEMP"]) as tmp:
        proof, layout = qualify_publication(Path(tmp), inputs)
        verify_transfer_layout(layout, proof)
        destination = publication_directory()
        destination.mkdir(mode=0o700)
        shutil.move(layout, destination / "oci")
        (destination / "proof.json").write_text(json.dumps(proof), encoding="utf-8")


class NoRegistryRedirect(HTTPRedirectHandler):
    def redirect_request(self, request, response, code, message, headers, url):
        raise QualificationError("Unexpected redirect during package verification")


def fetch_package(token):
    request = Request(PACKAGE_API, headers={
        "Authorization": f"Bearer {token}",
        "Accept": "application/vnd.github+json",
        "X-GitHub-Api-Version": "2026-03-10",
    })
    client = build_opener(ProxyHandler({}), NoRegistryRedirect())
    try:
        with client.open(request, timeout=20) as response:
            require(response.status == 200, "Unexpected authenticated package metadata status")
            return strict_json(response.read(64 * 1024 + 1), 64 * 1024)
    except HTTPError as error:
        with error:
            require(error.code == 404, f"Package visibility API rejected access ({error.code})")
        return None
    except (URLError, OSError) as error:
        raise QualificationError("Authenticated package metadata request failed") from error


def verify_anonymous_namespace():
    host, namespace = PUBLICATION_TARGET.split("/", 1)
    query = urlencode({"service": host, "scope": f"repository:{namespace}:pull"})
    client = build_opener(ProxyHandler({}), NoRegistryRedirect())
    request = Request(f"https://{host}/token?{query}")
    try:
        with client.open(request, timeout=20) as response:
            require(response.status == 200, "Unexpected anonymous GHCR token status")
            token = strict_json(response.read(16385), 16384).get("token")
    except HTTPError as error:
        with error:
            require(error.code == 403, "Uncertain anonymous GHCR token status")
            payload = strict_json(error.read(16385), 16384)
        errors = payload.get("errors")
        require(set(payload) == {"errors"} and isinstance(errors, list) and len(errors) == 1
                and isinstance(errors[0], dict) and errors[0].get("code") == "DENIED",
                "GHCR did not explicitly deny anonymous pull scope")
        return
    except (URLError, OSError) as error:
        raise QualificationError("Anonymous GHCR token probe failed") from error

    require(valid_token(token, r"[A-Za-z0-9._~+/-]{1,8192}={0,2}"), "Invalid anonymous GHCR token")
    tags = Request(f"https://{host}/v2/{namespace}/tags/list?n=1",
                   headers={"Authorization": f"Bearer {token}"})
    try:
        with client.open(tags, timeout=20) as response:
            require(response.status == 200, "Unexpected anonymous GHCR tags status")
            raise QualificationError("GHCR package is accessible anonymously")
    except (URLError, OSError) as error:
        raise QualificationError("Anonymous GHCR tags probe failed") from error


def private_package_id(token):
    package = fetch_package(token)
    if package is None:
        return None
    owner, package_id = package.get("owner"), package.get("id")
    require(isinstance(owner, dict) and owner.get("login") == "issa-diallo"
            and package.get("visibility") == "private"
            and package.get("name") == "dossiercle-s01-redis"
            and package.get("package_type") == "container"
            and type(package_id) is int and package_id > 0,
            "GHCR package does not match approved private scope")
    repository = package.get("repository")
    require(repository is None or (
        isinstance(repository, dict) and type(repository.get("id")) is int
        and repository["id"] == REPOSITORY_ID
        and repository.get("full_name", "issa-diallo/dossiercle") == "issa-diallo/dossiercle"
    ), "GHCR package is linked to a different repository")
    return package_id


def confirm_private_package(token, package_id):
    verify_anonymous_namespace()
    require(private_package_id(token) == package_id, "Private GHCR package identity is missing or changed")


def wait_for_private_package(token):
    for delay in (0, 2, 4, 8, 16):
        if delay:
            sleep(delay)
        verify_anonymous_namespace()
        package_id = private_package_id(token)
        if package_id is not None:
            return package_id
    raise QualificationError("Private GHCR package identity was not confirmed after bootstrap")


def make_bootstrap_layout(layout):
    blobs = layout / "blobs" / "sha256"
    blobs.mkdir(parents=True)

    def write_blob(value, media_type):
        data = json.dumps(value, sort_keys=True, separators=(",", ":")).encode()
        digest = sha256(data)
        (blobs / digest).write_bytes(data)
        return {"mediaType": media_type, "digest": f"sha256:{digest}", "size": len(data)}

    platform = {"architecture": "amd64", "os": "linux"}
    config = write_blob(platform | {
        "config": {"Labels": {"org.opencontainers.image.source": "https://github.com/issa-diallo/dossiercle"}},
        "rootfs": {"type": "layers", "diff_ids": []},
    }, "application/vnd.oci.image.config.v1+json")
    manifest = write_blob({
        "schemaVersion": 2, "mediaType": "application/vnd.oci.image.manifest.v1+json",
        "config": config, "layers": [],
    }, "application/vnd.oci.image.manifest.v1+json")
    (layout / "index.json").write_text(json.dumps({
        "schemaVersion": 2, "manifests": [manifest | {"platform": platform}],
    }), encoding="utf-8")
    (layout / "oci-layout").write_text('{"imageLayoutVersion":"1.0.0"}', encoding="utf-8")
    return manifest["digest"], layout_blob(layout, manifest, 4096)


def registry_read_options(registry_config, plain_http):
    options = ["--registry-config", str(registry_config)] if registry_config else []
    if plain_http:
        options.append("--plain-http")
    return options


def require_unused_bootstrap_tag(tool, reference, registry_config=None, *, plain_http=False):
    options = registry_read_options(registry_config, plain_http)
    result = subprocess.run([
        str(tool), "manifest", "fetch", "--descriptor", *options, reference,
    ], capture_output=True, timeout=60)
    require(result.returncode != 0, "GHCR bootstrap tag already exists")
    # Pinned ORAS maps a missing registry manifest to this reference-specific result.
    not_found = f'Error response from registry: failed to find "{reference}": {reference}: not found\n'
    require(result.returncode == 1 and not result.stdout and result.stderr == not_found.encode(),
            "Could not verify that the GHCR bootstrap tag is unused")


def copy_and_readback(tool, layout, manifest, expected_bytes, destination, *,
                      registry_config=None, plain_http=False, tag=None):
    copy_opts = ["--to-registry-config", str(registry_config)] if registry_config else []
    if plain_http:
        copy_opts.append("--to-plain-http")
    fetch_opts = registry_read_options(registry_config, plain_http)
    tag_reference = destination + ":" + (tag if tag is not None else "sha256-" + manifest[7:])
    config = json.loads(expected_bytes)["config"]
    config_bytes = layout_blob(layout, config, 256 * 1024)
    subprocess.run([
        str(tool), "cp", "--from-oci-layout", *copy_opts, f"{layout}@{manifest}", tag_reference,
    ], check=True, timeout=300)
    for reference in (tag_reference, f"{destination}@{manifest}"):
        copied = subprocess.check_output([
            str(tool), "manifest", "fetch", *fetch_opts, reference,
        ], timeout=60)
        require(copied == expected_bytes, "Registry readback differs from verified manifest")
    copied_config = subprocess.check_output([
        str(tool), "blob", "fetch", "--output", "-", *fetch_opts, f'{destination}@{config["digest"]}',
    ], timeout=60)
    require(copied_config == config_bytes, "Registry readback differs from verified configuration")


def publish_for_dispatch():
    token = os.environ.pop("S01_REDIS_PACKAGE_TOKEN", "")
    inputs = publication_inputs()
    qualified = previous_qualification(inputs)
    destination = publication_directory()
    with (destination / "proof.json").open("rb") as stream:
        local = strict_json(stream.read(8193), 8192)
    verify_publication_proof(local, *inputs)
    layout = destination / "oci"
    manifest_bytes = verify_transfer_layout(layout, local)
    require(token, "Missing package-write token")
    verify_anonymous_namespace()
    package_id = private_package_id(token)
    with TemporaryDirectory(prefix="s01-redis-transfer-", dir=os.environ["RUNNER_TEMP"]) as tmp:
        work = Path(tmp)
        tool = work / "oras"
        config = work / "registry.json"
        install_tool("oras", ORAS, tool)
        subprocess.run([
            str(tool), "login", "--registry-config", str(config), "--username",
            os.environ["GITHUB_ACTOR"], "--password-stdin", "ghcr.io",
        ], check=True, input=(token + "\n").encode(), capture_output=True, timeout=60)
        if package_id is None:
            source = inputs[0]
            tag = f'bootstrap-{source["runId"]}-{source["attempt"]}'
            require_unused_bootstrap_tag(tool, f"{PUBLICATION_TARGET}:{tag}", config)
            bootstrap = work / "bootstrap"
            digest, body = make_bootstrap_layout(bootstrap)
            copy_and_readback(tool, bootstrap, digest, body, PUBLICATION_TARGET,
                              registry_config=config, tag=tag)
            package_id = wait_for_private_package(token)
        confirm_private_package(token, package_id)
        copy_and_readback(tool, layout, qualified["manifest"], manifest_bytes, PUBLICATION_TARGET,
                          registry_config=config)
        confirm_private_package(token, package_id)
    print(f"Verified private OCI {PUBLICATION_TARGET}@{qualified['manifest']} (package ID {package_id})")


if __name__ == "__main__":
    actions = {
        "candidate": candidate,
        "qualify-publication": qualify_for_dispatch,
        "reproduce": reproduce_for_dispatch,
        "publish": publish_for_dispatch,
    }
    command = sys.argv[1] if len(sys.argv) == 2 else "candidate" if len(sys.argv) == 1 else None
    require(command in actions, "Unknown Redis qualification command")
    try:
        actions[command]()
    except QualificationError as error:
        raise SystemExit(str(error)) from None
