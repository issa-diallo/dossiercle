from collections import Counter
from concurrent.futures import ThreadPoolExecutor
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
from time import sleep
from urllib.parse import urlencode, urlsplit
from urllib.error import HTTPError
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

def run(command, reason, log, allowed=(0,), timeout=600):
    with log.open("wb") as output:
        result = subprocess.run(command, stdout=output, stderr=subprocess.STDOUT, timeout=timeout)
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

LEVELS = "UNKNOWN,LOW,MEDIUM,HIGH,CRITICAL"
BUILD_ENV = {
    "HOME": "/source/.s01/home",
    "TMPDIR": "/source/.s01/tmp",
    "CI": "true",
    "TZ": "UTC",
    "LC_ALL": "C.UTF-8",
    "NPM_CONFIG_MANAGE_PACKAGE_MANAGER_VERSIONS": "false",
    "NODE_OPTIONS": "--max-old-space-size=3072",
    "GOMAXPROCS": "3",
    "GOENV": "off",
    "GOPROXY": "off",
    "GOSUMDB": "off",
    "GOTOOLCHAIN": "local",
    "GOOS": "linux",
    "GOARCH": "amd64",
    "CGO_ENABLED": "0",
    "GOCACHE": "/source/.s01/go-cache",
    "GOPATH": "/source/.s01/go-path",
    "PATH": "/tools/go/bin:/tools/node/bin:/usr/bin:/bin",
}


def checked_download(pin, name):
    data = download(pin["url"], pin["bytes"])
    require(len(data) == pin["bytes"], f"{name}: size mismatch")
    verify_payload(data, pin["bytes"], pin["sha256"], name)
    return data


def checked_archive(pin, path):
    require(urlsplit(pin["url"]).scheme == "https", "Non-HTTPS archive download")
    digest = hashlib.sha256()
    size = 0
    with build_opener(HttpsRedirect()).open(pin["url"], timeout=90) as source, path.open("xb") as target:
        while chunk := source.read(1024 * 1024):
            size += len(chunk)
            require(size <= pin["bytes"], "Archive exceeds its pinned size")
            digest.update(chunk)
            target.write(chunk)
    require(size == pin["bytes"] and digest.hexdigest() == pin["sha256"], "Archive digest mismatch")


def unpack(archive, target, log, strip=0, subtree=None):
    target.mkdir(exist_ok=True)
    command = ["tar", "--no-same-owner", "--no-same-permissions", "--extract",
               "--file", str(archive), "--strip-components", str(strip),
               "--directory", str(target)]
    if subtree:
        command += ["--wildcards", subtree]
    run(command, "Extract pinned archive", log)


def read_pinned_image(pin, layout=None):
    read = registry("registry.docker.io", pin["repository"])
    index = read("manifests", pin["index"])
    verify_payload(index, 256 * 1024, pin["index"], "Official image index")
    descriptor = platform_manifest(json.loads(index))
    require(descriptor["digest"] == pin["manifest"], "Official image platform pin mismatch")
    manifest = read("manifests", pin["manifest"])
    verify_payload(manifest, descriptor["size"], pin["manifest"], "Official image manifest")
    manifest_data = json.loads(manifest)
    config = manifest_data["config"]
    require(config["digest"] == pin["config"], "Official image config pin mismatch")
    config_data = read("blobs", config["digest"])
    verify_payload(config_data, config["size"], pin["config"], "Official image config")
    result = json.loads(config_data)
    require((result["os"], result["architecture"]) == ("linux", "amd64"),
            "Official image platform mismatch")
    if layout:
        blobs = layout / "blobs/sha256"
        blobs.mkdir(parents=True)
        (blobs / descriptor["digest"].removeprefix("sha256:")).write_bytes(manifest)
        (blobs / config["digest"].removeprefix("sha256:")).write_bytes(config_data)
        layers = manifest_data["layers"]
        require(0 < sum(item["size"] for item in layers) <= 32 * 1024 * 1024,
                "Official parent image layers exceed limit")
        for item in layers:
            data = read("blobs", item["digest"], item["size"])
            verify_payload(data, item["size"], item["digest"], "Official image layer")
            (blobs / item["digest"].removeprefix("sha256:")).write_bytes(data)
        (layout / "oci-layout").write_text('{"imageLayoutVersion":"1.0.0"}')
        (layout / "index.json").write_text(json.dumps({"schemaVersion": 2, "manifests": [descriptor]}))
    return result


def image_ref(pin):
    return f"docker.io/{pin['repository']}:{pin['tag']}@{pin['manifest']}"


def materialize_inputs(work, pins):
    archives = work / "archives"
    archives.mkdir()
    declarations = {"source": pins["source"]["archive"]}
    declarations.update({name: pin["archive"] for name, pin in pins["toolchains"].items()})
    for name, pin in declarations.items():
        (archives / name).write_bytes(checked_download(pin, name))
    checked_archive(pins["source"]["website"]["archive"], archives / "website")

    tools = work / "tools"
    tools.mkdir()
    log = work / "unpack.log"
    for name, directory in {"go": "go", "node": "node", "pnpm": "pnpm"}.items():
        unpack(archives / name, tools / directory, log, strip=1)

    packages = work / "packages"
    packages.mkdir()
    alpine = pins["alpine"]
    for name, pin in alpine["packages"].items():
        name_version = f"{name}-{pin['version']}.apk"
        url = f"{alpine['repo']}/{name_version}"
        (packages / name_version).write_bytes(checked_download({"url": url, **pin}, name))
    for name, pin in pins["notices"].items():
        checked_download(pin, name)


def compile_in_container(work, source, pins, network, shell, log):
    environment = {**BUILD_ENV, "SOURCE_DATE_EPOCH": str(pins["sourceDateEpoch"])}
    options = [
        "docker", "run", "--rm", "--init", "--platform", pins["platform"],
        "--user", f"{os.getuid()}:{os.getgid()}", "--read-only", "--cap-drop", "ALL",
        "--security-opt", "no-new-privileges", "--network", network, "--workdir", "/source/ui",
        "--mount", f"type=bind,source={source},target=/source",
        "--mount", f"type=bind,source={work / 'tools'},target=/tools,readonly",
    ]
    for name, value in environment.items():
        options.extend(["--env", f"{name}={value}"])
    run(options + [image_ref(pins["compilerImage"]), "/bin/sh", "-ec", shell],
        f"Compiler step in {network} network mode", log, timeout=1800)


def source_tree(work, pins, name):
    source = work / name
    unpack(work / "archives/source", source, work / f"{name}-unpack.log", strip=1)
    website = source / "internal/embeddocs/website"
    unpack(work / "archives/website", website, work / f"{name}-website.log",
           strip=1, subtree="*/pages/docs/*")
    require(any((website / "pages/docs").iterdir()), "Missing embedded docs from pinned gitlink")
    for path, digest in pins["source"]["files"].items():
        require(sha256((source / path).read_bytes()) == digest, f"{path}: unexpected source")
    for path in (".s01/home", ".s01/tmp", ".s01/output"):
        (source / path).mkdir(parents=True)
    return source


def normalize_prerendered_shell(shell, epoch):
    # TanStack serializes live Date.now() into its static root-route hydration state.
    # Fix that one timestamp before embedding, without rewriting any generated asset.
    marker = rb'(i:"__root__\x00",u:)[0-9]{13}(?=,s:"success",ssr:!0)'
    replacement = str(epoch * 1000).encode()
    require(re.fullmatch(rb"[0-9]{13}", replacement), "Invalid source build epoch")
    output, count = re.subn(marker, lambda match: match[1] + replacement, shell.read_bytes())
    require(count == 1, "Expected one TanStack prerender timestamp in the upstream shell")
    shell.write_bytes(output)


def build_binary(work, source, pins):
    toolchain = pins["toolchains"]
    version = pins["source"]["version"]
    commit = pins["source"]["commit"]
    require(re.fullmatch(r"[0-9]+\.[0-9]+\.[0-9]+", version) and re.fullmatch(r"[0-9a-f]{40}", commit),
            "Inngest version/commit pins malformed")
    for pin in toolchain.values():
        require(re.fullmatch(r"[0-9]+\.[0-9]+\.[0-9]+", pin["version"]), "Malformed toolchain version")

    script = f"""
    test "$(node --version)" = v{toolchain["node"]["version"]}
    test "$(node /tools/pnpm/bin/pnpm.cjs --version)" = {toolchain["pnpm"]["version"]}
    test "$(go version)" = 'go version go{toolchain["go"]["version"]} linux/amd64'
    node /tools/pnpm/bin/pnpm.cjs install --offline --frozen-lockfile --ignore-scripts --store-dir=/source/.s01/store
    node /tools/pnpm/bin/pnpm.cjs --filter @inngest/dev-server-ui run build
    """
    compile_in_container(work, source, pins, "none", script, work / f"{source.name}-ui.log")
    output = source / "ui/apps/dev-server-ui/dist"
    normalize_prerendered_shell(output / "client/_shell.html", pins["sourceDateEpoch"])
    shutil.copytree(output, source / "pkg/devserver/static", dirs_exist_ok=True)

    script = f"""
    cd /source
    go build -p 3 -mod=vendor -trimpath -buildvcs=false \
      -ldflags='-s -w -X github.com/inngest/inngest/pkg/inngest/version.Version={version} -X github.com/inngest/inngest/pkg/inngest/version.Hash={commit[:7]}' \
      -o .s01/output/inngest ./cmd
    go version -m .s01/output/inngest > .s01/output/go-version.txt
    """
    compile_in_container(work, source, pins, "none", script, work / f"{source.name}-compile.log")
    for path, digest in pins["source"]["files"].items():
        require(sha256((source / path).read_bytes()) == digest, f"{path}: source changed during build")
    output = source / ".s01/output"
    metadata = (output / "go-version.txt").read_text()
    require(f"go{toolchain['go']['version']}\n" in metadata
            and "\tbuild\tCGO_ENABLED=0" in metadata and "\tbuild\tGOARCH=amd64" in metadata
            and "\tbuild\tGOOS=linux" in metadata, "Unexpected Go executable metadata")
    binary = output / "inngest"
    elf_headers = subprocess.check_output(["readelf", "-lW", str(binary)], text=True)
    require("INTERP" not in elf_headers and "Requesting program interpreter" not in elf_headers,
            "Inngest binary requires a dynamic program interpreter")

    assets = source / "pkg/devserver/static/client"
    files = {
        path.relative_to(assets).as_posix(): sha256(path.read_bytes())
        for path in sorted(assets.rglob("*")) if path.is_file()
    }
    shell = (assets / "_shell.html").read_text()
    scripts = re.findall(r'["\'](/assets/[A-Za-z0-9_.-]+\.js)["\']', shell)
    require(scripts and all(asset.removeprefix("/") in files for asset in scripts),
            "Original UI shell is missing generated JavaScript")
    return binary, {
        "binarySha256": sha256(binary.read_bytes()), "goVersion": toolchain["go"]["version"],
        "staticLinuxAmd64": True, "assets": len(files),
        "prerenderEpoch": pins["sourceDateEpoch"],
        "assetManifestSha256": sha256(json.dumps(files, sort_keys=True).encode()),
        "uiScript": scripts[0], "uiScriptSha256": files[scripts[0].removeprefix("/")],
    }


def compile_twice(work, pins):
    primary = source_tree(work, pins, "primary")
    repeat = source_tree(work, pins, "repeat")
    # Fetch only the integrity-locked pnpm store before entering the offline build.
    compile_in_container(work, primary, pins, "bridge",
                         "node /tools/pnpm/bin/pnpm.cjs fetch --frozen-lockfile --ignore-scripts "
                         "--config.registry=https://registry.npmjs.org/ --store-dir=/source/.s01/store",
                         work / "pnpm-fetch.log")
    shutil.copytree(primary / ".s01/store", repeat / ".s01/store", symlinks=True)
    for virtual_store in (primary / "ui/node_modules", repeat / "ui/node_modules"):
        if virtual_store.exists():
            shutil.rmtree(virtual_store)
    def clean_build(source):
        result = build_binary(work, source, pins)
        for path in ("ui/node_modules", ".s01/store", ".s01/go-cache"):
            shutil.rmtree(source / path)
        return result

    with ThreadPoolExecutor(max_workers=2) as builds:
        (first, proof), (second, repeat_proof) = builds.map(clean_build, (primary, repeat))
    require(proof == repeat_proof, "Clean upstream source builds disagree")
    return (first, second), proof


def export_image(work, pins, binary, recipe, label, tag):
    context = work / f"{label}-context"
    context.mkdir()
    shutil.copyfile(recipe, context / "Dockerfile")
    shutil.copyfile(binary, context / "inngest")
    shutil.copyfile(work / "primary/LICENSE.md", context / "LICENSE.md")
    shutil.copytree(work / "packages", context / "packages")
    layout = work / f"{label}-oci"
    archive = work / f"{label}.tar"
    builder = f"s01-inngest-{label}-{secrets.token_hex(6)}"
    log = work / f"{label}-image.log"
    run(["docker", "buildx", "create", "--name", builder, "--driver", "docker-container",
         "--driver-opt", f"image={pins['buildkit']}"], "Create pinned builder", log)
    try:
        run(["docker", "buildx", "build", "--builder", builder, "--platform", pins["platform"],
             "--network", "none", "--no-cache", "--provenance=false", "--sbom=false",
             "--build-arg", f"PARENT_IMAGE={image_ref(pins['parent'])}",
             "--build-arg", f"SOURCE_DATE_EPOCH={pins['sourceDateEpoch']}",
             "--output", f"type=oci,tar=false,rewrite-timestamp=true,dest={layout}",
             "--output", f"type=docker,name={tag},rewrite-timestamp=true,dest={archive}",
             str(context)], f"Build {label} OCI", log, timeout=1200)
    finally:
        run(["docker", "buildx", "rm", builder], "Remove ephemeral builder", work / f"{label}-cleanup.log")
    return layout, archive


def check_payload_layer(layout, descriptor, filenames):
    raw = layout_blob(layout, descriptor, 256 * 1024 * 1024)
    found = {}
    with tarfile.open(fileobj=io.BytesIO(raw), mode="r|*") as archive:
        for member in archive:
            name = str(PurePosixPath(member.name))
            require(not name.endswith(".apk") and name != "var/log/apk.log", "APK or log leaked into the image")
            if name in filenames:
                require(member.isfile() and 0 < member.size <= 256 * 1024 * 1024, "Unexpected image payload")
                require(name not in found, "Unexpected repeated path in the image payload")
                found[name] = sha256(archive.extractfile(member).read())
    return found


def identify_image(layout, parent, pins, executable):
    index = (layout / "index.json").read_bytes()
    platform = platform_manifest(json.loads(index))
    manifest = json.loads(layout_blob(layout, platform, 256 * 1024))
    config = json.loads(layout_blob(layout, manifest["config"], 256 * 1024))
    require((config["os"], config["architecture"]) == ("linux", "amd64"), "Unexpected output platform")
    expected_config = {**parent["config"], "Cmd": ["inngest"], "ArgsEscaped": True}
    require(config["config"] == expected_config, "Unexpected image config")
    require(config["rootfs"]["diff_ids"][:-3] == parent["rootfs"]["diff_ids"],
            "Expected only APK, binary and notice layers")
    expected = {"bin/inngest": executable["binarySha256"],
                "usr/share/licenses/inngest/LICENSE.md": pins["source"]["files"]["LICENSE.md"]}
    expected.update({pin["path"]: pin["installedSha256"] for pin in pins["alpine"]["packages"].values()
                     if "path" in pin})
    found = {}
    for layer in manifest["layers"][-3:]:
        rows = check_payload_layer(layout, layer, expected)
        require(not found.keys() & rows.keys(), "An expected file was overwritten")
        found.update(rows)
    require(found == expected, "Image payload differs from verified notice, OpenSSL pins, or executable")
    identity = {"index": "sha256:" + sha256(index), "manifest": platform["digest"],
                "config": manifest["config"]["digest"],
                "layers": [row["digest"] for row in manifest["layers"]]}
    return identity, config["rootfs"]["diff_ids"]


def docker_result(*arguments, allowed=(0,)):
    result = subprocess.run(["docker", *arguments], capture_output=True, timeout=150)
    require(result.returncode in allowed, f"Docker {arguments[0]} failed (exit {result.returncode})")
    return result.stdout


def smoke_mode(image, ui_script, enabled):
    command = ["inngest", "start", "--host", "127.0.0.1", "--port", "8288",
               "--sqlite-dir", "/tmp/s01", "--queue-workers", "5",
               "--event-key", f"s01-fixture-{secrets.token_hex(12)}",
               "--signing-key", secrets.token_hex(32)]
    if not enabled:
        command.append("--no-ui")
    container = docker_result("create", "--pull", "never", "--network", "none", "--read-only",
                              "--cap-drop", "ALL", "--security-opt", "no-new-privileges",
                              "--tmpfs", "/tmp:rw,nosuid,nodev", "--env", "HOME=/tmp",
                              image, "/bin/sh", "-ec", 'mkdir -p /tmp/s01 && exec "$@"',
                              "s01-inngest", *command).decode().strip()
    try:
        docker_result("start", container)
        base = "http://127.0.0.1:8288"
        result = docker_result(
            "exec", container, "/bin/sh", "-ec",
            'i=0; until wget -q -T 2 -O /dev/null "$1/health"; do '
            'i=$((i+1)); test "$i" -lt 30; sleep 1; done; '
            'test -s /etc/ssl/certs/ca-certificates.crt; test -r /usr/share/zoneinfo/UTC; '
            'test -s /usr/share/licenses/inngest/LICENSE.md; echo healthy',
            "s01-smoke", base)
        require(result.strip() == b"healthy", "Inngest readiness check failed")
        if enabled:
            page = docker_result("exec", container, "wget", "-q", "-T", "2", "-O", "-", base)
            require(ui_script["uiScript"].encode() in page, "Inngest UI is not the rebuilt shell")
            asset = docker_result("exec", container, "wget", "-q", "-T", "2", "-O", "-",
                                  base + ui_script["uiScript"])
            require(sha256(asset) == ui_script["uiScriptSha256"], "Inngest did not serve the rebuilt UI asset")
        else:
            docker_result("exec", container, "/bin/sh", "-ec",
                          'for path in / /v0/gql; do '
                          'if response=$(wget -S -T 2 -O /dev/null "$1$path" 2>&1); then exit 1; fi; '
                          'printf "%s\n" "$response" | grep -Eq "HTTP/[0-9.]+ 404"; done',
                          "s01-smoke", base)
    finally:
        docker_result("rm", "--force", container)


def smoke_image(archive, tag, identity, layers, compiled, pins):
    docker_result("image", "load", "--input", str(archive))
    try:
        [loaded] = json.loads(docker_result("image", "inspect", tag))
        require(loaded["Id"] == identity["config"] and loaded["RootFS"]["Layers"] == layers,
                "The smoke image does not match the scanned OCI")
        version = docker_result("run", "--rm", "--pull", "never", "--network", "none",
                                identity["config"], "inngest", "--version")
        require(pins["source"]["version"].encode() in version, "Inngest CLI version mismatch")
        smoke_mode(identity["config"], compiled, enabled=True)
        smoke_mode(identity["config"], compiled, enabled=False)
    finally:
        docker_result("image", "rm", tag)


def scan_target(work, tools, label, image, layout, expected_config):
    sbom_path = work / f"{label}-sbom.json"
    summary = {}
    run([str(tools["syft"]), f"oci-dir:{layout}", "--platform", "linux/amd64",
         "-o", f"cyclonedx-json={sbom_path}"], f"{label} SBOM", work / "syft.log")
    sbom = sbom_path.read_bytes()
    summary["sbomSha256"] = sha256(sbom)
    summary["sbomPackages"] = sbom_projection(json.loads(sbom))
    for scanner, field in {"vuln": "Vulnerabilities", "secret": "Secrets", "license": "Licenses"}.items():
        raw = work / f"{label}-{scanner}.json"
        options = ["--scanners", scanner, "--severity", LEVELS, "--exit-code", "42",
                   "--skip-db-update", "--skip-java-db-update", "--offline-scan",
                   "--skip-check-update", "--skip-version-check", "--disable-telemetry",
                   "--ignorefile", "/dev/null", "--format", "json", "--output", str(raw)]
        if scanner == "vuln":
            options += ["--list-all-pkgs", "--ignore-unfixed=false"]
        if scanner == "license":
            options.append("--license-full")
        status = run(tools["trivy"] + options + ["--input", str(layout)],
                     f"{label} {scanner}", work / "trivy.log", (0, 42))
        content = raw.read_bytes()
        data = json.loads(content)
        require(data["SchemaVersion"] == 2 and data["ArtifactType"] == "container_image"
                and data["Metadata"]["ImageID"] == expected_config, "Scanner identity differs")
        findings = [item for row in data.get("Results", []) for item in row.get(field, [])]
        require(bool(findings) == (status == 42), "Scanner results and exit code disagree")
        counts = Counter(public_label(item["Severity"]) for item in findings)
        require(not set(counts) - set(LEVELS.split(",")), "Unexpected scanner severity")
        summary[scanner] = {"exitCode": status, "counts": dict(counts),
                            "reportSha256": sha256(content)}
        if scanner == "vuln":
            summary[scanner]["advisories"] = sorted({
                public_label(item["VulnerabilityID"]) for item in findings
            })
            if label == "candidate":
                coverage = {row.get("Type") for row in data.get("Results", [])}
                require({"alpine", "gobinary"} <= coverage, "Candidate lacks Alpine or Go scan coverage")
        if scanner == "license":
            summary[scanner]["rows"] = [
                {key: public_label(item[key]) for key in ("PkgName", "Name", "Severity") if item.get(key)}
                for item in findings
            ]
    return {"image": image, **summary}


def verify_candidate_scans(scans, pins):
    scan = scans["candidate"]
    require(not (scan["vuln"]["counts"].get("HIGH", 0) or scan["vuln"]["counts"].get("CRITICAL", 0)),
            "Candidate has HIGH or CRITICAL vulnerabilities")
    require(scan["secret"]["exitCode"] == 0, "Candidate has secret findings")
    baseline = dict(apk_inventory(scans["parent"]["sbomPackages"]))
    expected = {**baseline, **{name: pin["version"] for name, pin in pins["alpine"]["packages"].items()}}
    require(dict(apk_inventory(scan["sbomPackages"])) == expected, "Unexpected Alpine package inventory")
    packages = scan["sbomPackages"]
    require(any(item["purl"].startswith("pkg:golang/") for item in packages), "SBOM lacks Go dependency coverage")


def qualify(work, proof):
    pins_path = Path("infra/images/s01-inngest/pins.json")
    recipe = pins_path.with_name("Dockerfile")
    pins = json.loads(pins_path.read_bytes())
    head = subprocess.check_output(["git", "rev-parse", "HEAD"], text=True).strip()
    verify_revision(head, os.environ["HEAD_SHA"])
    require(pins["platform"] == "linux/amd64", "Unsupported platform")
    proof.update(head=head, base=os.environ["BASE_SHA"],
                 tree=subprocess.check_output(["git", "rev-parse", "HEAD^{tree}"], text=True).strip(),
                 runId=os.environ["GITHUB_RUN_ID"], attempt=os.environ["GITHUB_RUN_ATTEMPT"],
                 recipeSha256=sha256(recipe.read_bytes()), pinsSha256=sha256(pins_path.read_bytes()),
                 source=pins["source"], platform=pins["platform"], compiler=pins["compilerImage"],
                 parent=pins["parent"], noticeSources=pins["notices"],
                 scannerPins={name: pins[name] for name in ("trivy", "syft")})
    read_pinned_image(pins["compilerImage"])
    parent_layout = work / "parent-oci"
    parent_config = read_pinned_image(pins["parent"], parent_layout)
    materialize_inputs(work, pins)
    binaries, proof["compile"] = compile_twice(work, pins)
    tag = f"s01-inngest-candidate:{secrets.token_hex(8)}"
    primary = export_image(work, pins, binaries[0], recipe, "primary", tag)
    repeat = export_image(work, pins, binaries[1], recipe, "repeat", tag)
    identity, layers = identify_image(primary[0], parent_config, pins, proof["compile"])
    require((identity, layers) == identify_image(repeat[0], parent_config, pins, proof["compile"]),
            "Two isolated builds produced different OCI identities")
    proof["candidate"] = identity

    tools = {}
    for name in ("trivy", "syft"):
        install_tool(name, pins[name], work / name)
        tools[name] = work / name
    cache = work / "trivy-cache"
    tools["trivy"] = [str(tools["trivy"]), "--cache-dir", str(cache), "image"]
    proof["databases"] = {
        key: prepare_database(tools["trivy"], cache, work / "db.log", pins["trivy"]["databases"][key], directory)
        for key, directory in (("vulnerability", "db"), ("java", "java-db"))
    }
    proof["scans"] = {
        "parent": scan_target(work, tools, "parent", pins["parent"]["manifest"],
                              parent_layout, pins["parent"]["config"]),
        "candidate": scan_target(work, tools, "candidate", identity["manifest"],
                                 primary[0], identity["config"]),
    }
    verify_candidate_scans(proof["scans"], pins)
    smoke_image(primary[1], tag, identity, layers, proof["compile"], pins)
    proof["smoke"] = {"health": "PASS", "upstreamUi": "PASS", "noUi": "PASS",
                      "caTimezoneAndNotice": "PASS", "hostPort": False, "persistence": "synthetic fixture"}
    return primary[0]


def candidate():
    runner_temp = Path(os.environ["RUNNER_TEMP"])
    proof = {"scope": "Proof-only Linux amd64 Inngest candidate, private test fixture"}
    try:
        with TemporaryDirectory(prefix="s01-inngest-", dir=runner_temp) as temporary:
            qualify(Path(temporary), proof)
        proof["status"] = "PASS"
    except QualificationError as error:
        proof.update(status="BLOCKED", reason=str(error))
    except (OSError, ValueError, KeyError, TypeError, tarfile.TarError, subprocess.SubprocessError) as error:
        proof.update(status="ERROR", reason=type(error).__name__)
    finally:
        (runner_temp / "s01-inngest-evidence.json").write_text(json.dumps(proof, indent=2) + "\n")
        with Path(os.environ["GITHUB_STEP_SUMMARY"]).open("a") as summary:
            summary.write("### S01 Inngest candidate\n\n")
            summary.write(f"**{proof['status']}** on {proof.get('head', 'unverified head')}.\n")
            if "reason" in proof:
                summary.write(f"\n{proof['reason']}\n")
            if "candidate" in proof:
                summary.write(f"\nManifest: `{proof['candidate']['manifest']}`\n")
    raise SystemExit(0 if proof["status"] == "PASS" else 1)


REPOSITORY = "issa-diallo/dossiercle"
REPOSITORY_ID = 1393774761
PACKAGE_NAME = "dossiercle-s01-inngest"
TARGET = f"ghcr.io/issa-diallo/{PACKAGE_NAME}"
WORKFLOW = ".github/workflows/s01-inngest-publish.yml"
PACKAGE_API = f"https://api.github.com/user/packages/container/{PACKAGE_NAME}"
ORAS = {
    "url": "https://github.com/oras-project/oras/releases/download/v1.3.0/oras_1.3.0_linux_amd64.tar.gz",
    "sha256": "6cdc692f929100feb08aa8de584d02f7bcc30ec7d88bc2adc2054d782db57c64",
}
DATABASE_SCHEMAS = {"vulnerability": ("trivy-db", 2), "java": ("trivy-java-db", 1)}
HASH = r"[0-9a-f]{64}"
DIGEST = "sha256:" + HASH
OWNER = r"[A-Za-z0-9](?:[A-Za-z0-9-]{0,37}[A-Za-z0-9])?"
RECEIPT_FIELDS = {
    "repositoryId", "manifest", "config", "sourceInventorySha256", "noticeManifestSha256",
    "license", "reviewedBy", "reviewedAt", "visibility",
}
IMAGE_KEYS = ("index", "manifest", "config", "layers")
OCI_MANIFEST = "application/vnd.oci.image.manifest.v1+json"


def matches(value, pattern):
    return isinstance(value, str) and re.fullmatch(pattern, value) is not None


def unique_object(pairs):
    value = dict(pairs)
    require(len(pairs) == len(value), "Duplicate JSON property")
    return value


def invalid_constant(_value):
    raise QualificationError("Invalid JSON constant")


def strict_json(data, limit):
    require(0 < len(data) <= limit, "Invalid JSON size")
    try:
        value = json.loads(data, object_pairs_hook=unique_object, parse_constant=invalid_constant)
    except (ValueError, RecursionError) as error:
        raise QualificationError("Invalid JSON document") from error
    require(isinstance(value, dict), "Expected JSON object")
    return value


def validate_redistribution(raw, expected_hash, manifest):
    require(matches(manifest, DIGEST) and matches(expected_hash, HASH), "Invalid requested digest")
    data = raw.encode()
    require(0 < len(data) <= 4096 and sha256(data) == expected_hash, "Redistribution receipt changed or missing")
    receipt = strict_json(data, 4096)
    require(set(receipt) == RECEIPT_FIELDS, "Unexpected redistribution receipt fields")
    require(type(receipt["repositoryId"]) is int and receipt["repositoryId"] == REPOSITORY_ID
            and receipt["manifest"] == manifest and receipt["visibility"] == "private"
            and receipt["license"] == "SSPL-1.0", "Redistribution receipt does not cover this private OCI")
    require(matches(receipt["config"], DIGEST) and matches(receipt["sourceInventorySha256"], HASH)
            and matches(receipt["noticeManifestSha256"], HASH) and matches(receipt["reviewedBy"], OWNER),
            "Invalid redistribution receipt identity")
    require(aware_timestamp(receipt, "reviewedAt") <= datetime.now(timezone.utc),
            "Redistribution review is dated in the future")
    return receipt


def validate_dispatch(environment):
    expected = {
        "GITHUB_REPOSITORY": REPOSITORY, "GITHUB_REPOSITORY_ID": str(REPOSITORY_ID),
        "GITHUB_EVENT_NAME": "workflow_dispatch", "GITHUB_REF": "refs/heads/main",
        "GITHUB_WORKFLOW_REF": f"{REPOSITORY}/{WORKFLOW}@refs/heads/main",
    }
    require(all(environment.get(key) == value for key, value in expected.items()),
            "Publication requires the canonical main dispatch")
    head = environment.get("GITHUB_SHA")
    require(matches(head, r"[0-9a-f]{40}") and environment.get("GITHUB_WORKFLOW_SHA") == head,
            "Workflow and source commit differ")
    require(all(matches(environment.get(key), r"[1-9][0-9]{0,19}")
                for key in ("GITHUB_RUN_ID", "GITHUB_RUN_ATTEMPT")), "Invalid GitHub run identity")
    return head


def publication_source():
    head = validate_dispatch(os.environ)
    actual = subprocess.check_output(["git", "rev-parse", "HEAD"], text=True).strip()
    verify_revision(actual, head)
    subprocess.run(["git", "diff", "--quiet", "HEAD", "--"], check=True, timeout=20)
    pins = Path("infra/images/s01-inngest/pins.json")
    files = {"recipeSha256": pins.with_name("Dockerfile"), "pinsSha256": pins,
             "qualifierSha256": pins.with_name("qualify.py"), "workflowSha256": Path(WORKFLOW)}
    return {
        "head": head, "base": head,
        "tree": subprocess.check_output(["git", "rev-parse", "HEAD^{tree}"], text=True).strip(),
        "runId": os.environ["GITHUB_RUN_ID"], "attempt": os.environ["GITHUB_RUN_ATTEMPT"],
        **{key: sha256(path.read_bytes()) for key, path in files.items()},
    }


def verify_publication_proof(proof, source, receipt, receipt_hash):
    expected = source | {
        "status": "PASS", "manifest": receipt["manifest"], "config": receipt["config"],
        "redistributionSha256": receipt_hash,
    }
    require(set(proof) == set(expected) | {"index", "layers", "databases", "sbomSha256"}
            and all(proof[field] == value for field, value in expected.items())
            and matches(proof["index"], DIGEST) and matches(proof["sbomSha256"], HASH),
            "Qualification proof differs from the current source, run or approved OCI")
    layers = proof["layers"]
    require(isinstance(layers, list) and 0 < len(layers) <= 32
            and all(matches(digest, DIGEST) for digest in layers) and len(set(layers)) == len(layers),
            "Invalid qualified OCI layer identities")
    databases = proof["databases"]
    require(isinstance(databases, dict) and set(databases) == set(DATABASE_SCHEMAS),
            "Missing scanner database proof")
    now = datetime.now(timezone.utc)
    for kind, (repository, schema) in DATABASE_SCHEMAS.items():
        database = databases[kind]
        require(isinstance(database, dict) and set(database) == {"schema", "reference", "updatedAt", "nextUpdate"}
                and type(database["schema"]) is int
                and matches(database["reference"], rf"ghcr\.io/aquasecurity/{repository}@{DIGEST}"),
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
    source, _, receipt_hash = inputs
    os.environ.update(HEAD_SHA=source["head"], BASE_SHA=source["base"])
    evidence = {}
    layout = qualify(work, evidence)
    observed_source = publication_source()
    require(observed_source == source
            and all(evidence[key] == observed_source[key] for key in evidence.keys() & source.keys()),
            "Publication source changed during qualification")
    compact = source | evidence["candidate"] | {
        "status": "PASS", "databases": evidence["databases"],
        "sbomSha256": evidence["scans"]["candidate"]["sbomSha256"], "redistributionSha256": receipt_hash,
    }
    verify_publication_proof(compact, *inputs)
    return compact, layout


def checked_layer(layout, layer):
    digest, size = layer["digest"], layer["size"]
    require(matches(digest, DIGEST) and type(size) is int and 0 < size <= 256 * 1024 * 1024,
            "Invalid transfer layer descriptor")
    path = layout / "blobs" / "sha256" / digest[7:]
    require(path.is_file() and not path.is_symlink() and path.stat().st_size == size, "Invalid transfer layer")
    with path.open("rb") as stream:
        require(hashlib.file_digest(stream, "sha256").hexdigest() == digest[7:], "Transfer layer digest differs")


def read_json_file(path, limit):
    require(path.is_file() and not path.is_symlink(), "Unexpected transfer file")
    with path.open("rb") as stream:
        data = stream.read(limit + 1)
    return strict_json(data, limit), data


def verify_transfer_layout(layout, proof):
    require(all(path.is_dir() and not path.is_symlink() for path in
                (layout, layout / "blobs", layout / "blobs/sha256")), "Unexpected OCI layout directory")
    metadata, _ = read_json_file(layout / "oci-layout", 1024)
    require(metadata == {"imageLayoutVersion": "1.0.0"}, "Invalid OCI layout version")
    index, index_bytes = read_json_file(layout / "index.json", 256 * 1024)
    descriptor = platform_manifest(index)
    require(index["schemaVersion"] == 2 and index["manifests"] == [descriptor]
            and descriptor["digest"] == proof["manifest"] and sha256(index_bytes) == proof["index"][7:],
            "OCI index differs from local qualification")
    manifest_bytes = layout_blob(layout, descriptor, 256 * 1024)
    manifest = strict_json(manifest_bytes, 256 * 1024)
    require(manifest["schemaVersion"] == 2 and manifest["mediaType"] == OCI_MANIFEST
            and manifest["config"]["digest"] == proof["config"], "Manifest differs from qualification")
    config_bytes = layout_blob(layout, manifest["config"], 256 * 1024)
    config = strict_json(config_bytes, 256 * 1024)
    require((config["os"], config["architecture"]) == ("linux", "amd64"), "Unexpected OCI platform")
    require([layer["digest"] for layer in manifest["layers"]] == proof["layers"], "OCI layer identities differ")
    for layer in manifest["layers"]:
        checked_layer(layout, layer)
    return manifest_bytes, config_bytes


def qualify_for_dispatch():
    inputs = publication_inputs()
    with TemporaryDirectory(prefix="s01-inngest-", dir=os.environ["RUNNER_TEMP"]) as scratch:
        proof, layout = qualify_publication(Path(scratch), inputs)
        verify_transfer_layout(layout, proof)
    with Path(os.environ["GITHUB_OUTPUT"]).open("a", encoding="utf-8") as output:
        output.write("qualification=" + json.dumps(proof, separators=(",", ":")) + "\n")
    print("Trusted qualification:", proof["manifest"])


def previous_qualification(inputs):
    proof = strict_json(os.environ["READ_ONLY_QUALIFICATION"].encode(), 8192)
    verify_publication_proof(proof, *inputs)
    return proof


def publication_directory():
    return Path(os.environ["RUNNER_TEMP"]) / "s01-inngest-publication"


def verify_reproduction(first, second):
    require(all(first[key] == second[key] for key in ("manifest", "config", "layers")),
            "Reproduced OCI differs from the read-only qualification")


def reproduce_for_dispatch():
    inputs = publication_inputs()
    qualified = previous_qualification(inputs)
    with TemporaryDirectory(prefix="s01-inngest-", dir=os.environ["RUNNER_TEMP"]) as scratch:
        proof, layout = qualify_publication(Path(scratch), inputs)
        verify_reproduction(qualified, proof)
        verify_transfer_layout(layout, proof)
        destination = publication_directory()
        destination.mkdir(mode=0o700)
        shutil.move(layout, destination / "oci")
        (destination / "proof.json").write_text(json.dumps(proof), encoding="utf-8")


class NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, request, response, code, message, headers, url):
        raise QualificationError("Unexpected redirect during publication check")


def verify_anonymous_denial():
    host, namespace = TARGET.split("/", 1)
    query = urlencode({"service": host, "scope": f"repository:{namespace}:pull"})
    client = build_opener(ProxyHandler({}), NoRedirect())
    try:
        with client.open(Request(f"https://{host}/token?{query}"), timeout=20):
            raise QualificationError("GHCR has not denied anonymous pull permission")
    except HTTPError as error:
        with error:
            require(error.code == 403, "Uncertain anonymous GHCR token response")
            payload = strict_json(error.read(16385), 16384)
        errors = payload.get("errors")
        require(set(payload) == {"errors"} and isinstance(errors, list) and len(errors) == 1
                and isinstance(errors[0], dict) and errors[0].get("code") == "DENIED",
                "GHCR did not explicitly deny anonymous pull permission")


def fetch_package(token):
    client = build_opener(ProxyHandler({}), NoRedirect())
    request = Request(PACKAGE_API, headers={
        "Authorization": f"Bearer {token}", "Accept": "application/vnd.github+json",
        "X-GitHub-Api-Version": "2026-03-10",
    })
    try:
        with client.open(request, timeout=20) as response:
            return strict_json(response.read(64 * 1024 + 1), 64 * 1024)
    except HTTPError as error:
        with error:
            require(error.code == 404, f"Package visibility lookup failed ({error.code})")
            payload = strict_json(error.read(16385), 16384)
        require(payload.get("message") == "Not Found", "Unexpected package metadata response")
        return None


def verify_private_package(token, *, allow_missing):
    package = fetch_package(token)
    if package is None:
        require(allow_missing, "Private package metadata is unavailable")
        return None
    owner = package.get("owner")
    require(isinstance(owner, dict) and owner.get("login") == "issa-diallo" and package.get("name") == PACKAGE_NAME
            and package.get("visibility") == "private" and package.get("package_type") == "container"
            and type(package.get("id")) is int and package["id"] > 0, "Package does not match the approved private scope")
    repository = package.get("repository")
    if repository is not None:
        require(isinstance(repository, dict) and repository.get("id") == REPOSITORY_ID
                and repository.get("full_name") == REPOSITORY, "Package is linked to another repository")
    return package["id"]


def copy_and_readback(tool, layout, proof, expected, destination, *, registry_config=None,
                      plain_http=False, tag=None):
    copy_opts = ["--to-registry-config", str(registry_config)] if registry_config else []
    fetch_opts = ["--registry-config", str(registry_config)] if registry_config else []
    if plain_http:
        copy_opts.append("--to-plain-http")
        fetch_opts.append("--plain-http")
    digest = proof["manifest"]
    reference_by_tag = f"{destination}:{tag or ('sha256-' + digest[7:])}"
    subprocess.run([str(tool), "cp", "--from-oci-layout", *copy_opts, f"{layout}@{digest}", reference_by_tag],
                   check=True, timeout=300)
    manifest_bytes, config_bytes = expected
    for reference in (reference_by_tag, f"{destination}@{digest}"):
        data = subprocess.check_output([str(tool), "manifest", "fetch", *fetch_opts, reference], timeout=60)
        require(data == manifest_bytes, "Registry readback differs from verified manifest")
    config_ref = f"{destination}@{proof['config']}"
    data = subprocess.check_output([str(tool), "blob", "fetch", *fetch_opts, "--output", "-", config_ref], timeout=60)
    require(data == config_bytes, "Registry readback differs from verified OCI configuration")



def create_bootstrap_layout(work):
    layout = work / "synthetic-bootstrap"
    blobs = layout / "blobs/sha256"
    blobs.mkdir(parents=True)
    (layout / "oci-layout").write_bytes(b'{"imageLayoutVersion":"1.0.0"}')

    def write_blob(value, media_type):
        data = json.dumps(value, separators=(",", ":")).encode()
        digest = sha256(data)
        (blobs / digest).write_bytes(data)
        return {"mediaType": media_type, "digest": "sha256:" + digest, "size": len(data)}

    # Only fixed public repository metadata is present. The root filesystem has no layers.
    platform = {"os": "linux", "architecture": "amd64"}
    config = write_blob({
        **platform,
        "config": {"Labels": {
            "org.opencontainers.image.source": f"https://github.com/{REPOSITORY}",
            "org.opencontainers.image.description": "DossierCle synthetic package visibility probe",
        }},
        "rootfs": {"type": "layers", "diff_ids": []},
    }, "application/vnd.oci.image.config.v1+json")
    manifest = write_blob({
        "schemaVersion": 2, "mediaType": OCI_MANIFEST, "config": config, "layers": [],
    }, OCI_MANIFEST)
    index = json.dumps({
        "schemaVersion": 2, "manifests": [manifest | {"platform": platform}],
    }, separators=(",", ":")).encode()
    (layout / "index.json").write_bytes(index)
    return layout, {"index": "sha256:" + sha256(index), "manifest": manifest["digest"],
                    "config": config["digest"], "layers": []}


def bootstrap_tag():
    run = os.environ["GITHUB_RUN_ID"]
    attempt = os.environ["GITHUB_RUN_ATTEMPT"]
    return f"s01-bootstrap-{run}-{attempt}-{secrets.token_hex(8)}"


def require_unused_bootstrap_tag(tool, reference, fetch_opts):
    result = subprocess.run([str(tool), "manifest", "fetch", "--descriptor", *fetch_opts, reference],
                            capture_output=True, text=True, timeout=60)
    missing = f'Error response from registry: failed to find "{reference}": {reference}: not found'
    require(result.returncode == 1 and not result.stdout and result.stderr.strip() == missing,
            "Bootstrap tag is occupied or its absence could not be verified")


def bootstrap_private_package(tool, work, registry_config):
    layout, proof = create_bootstrap_layout(work)
    tag = bootstrap_tag()
    require_unused_bootstrap_tag(tool, f"{TARGET}:{tag}", ["--registry-config", str(registry_config)])
    expected = verify_transfer_layout(layout, proof)
    copy_and_readback(tool, layout, proof, expected, TARGET, registry_config=registry_config, tag=tag)
    print(f"Verified synthetic bootstrap {tag} at {proof['manifest']}")


def wait_private_package(token):
    for delay in (0, 2, 4, 8):
        if delay:
            sleep(delay)
        package = verify_private_package(token, allow_missing=True)
        if package is not None:
            return package
    raise QualificationError("Private package metadata unavailable after synthetic bootstrap")


def confirm_private_package(token, package_id):
    verify_anonymous_denial()
    require(verify_private_package(token, allow_missing=False) == package_id,
            "Private package identity changed during transfer")


def publish_for_dispatch():
    token = os.environ.pop("S01_INNGEST_PACKAGE_TOKEN", "")
    inputs = publication_inputs()
    qualified = previous_qualification(inputs)
    destination = publication_directory()
    local, _ = read_json_file(destination / "proof.json", 8192)
    verify_publication_proof(local, *inputs)
    verify_reproduction(qualified, local)
    layout = destination / "oci"
    expected = verify_transfer_layout(layout, local)
    actor = os.environ.get("GITHUB_ACTOR")
    require(bool(token) and matches(actor, OWNER), "Missing package credentials")
    with TemporaryDirectory(prefix="s01-inngest-transfer-", dir=os.environ["RUNNER_TEMP"]) as scratch:
        tool = Path(scratch) / "oras"
        config = Path(scratch) / "registry.json"
        install_tool("oras", ORAS, tool)
        verify_anonymous_denial()
        package_id = verify_private_package(token, allow_missing=True)
        subprocess.run([str(tool), "login", "--registry-config", str(config), "--username", actor,
                        "--password-stdin", "ghcr.io"],
                       check=True, input=(token + "\n").encode(), capture_output=True, timeout=60)
        if package_id is None:
            # A masked REST 404 permits only the synthetic probe until private metadata is proven.
            bootstrap_private_package(tool, Path(scratch), config)
            verify_anonymous_denial()
            package_id = wait_private_package(token)
        confirm_private_package(token, package_id)
        copy_and_readback(tool, layout, local, expected, TARGET, registry_config=config)
        confirm_private_package(token, package_id)
    print(f"Verified private OCI {TARGET}@{qualified['manifest']} (package ID {package_id})")


if __name__ == "__main__":
    commands = {"candidate": candidate, "qualify-publication": qualify_for_dispatch,
                "reproduce": reproduce_for_dispatch, "publish": publish_for_dispatch}
    try:
        require(len(sys.argv) == 2 and sys.argv[1] in commands, "Unknown Inngest qualification command")
        commands[sys.argv[1]]()
    except QualificationError as error:
        raise SystemExit(str(error)) from None
    except (OSError, ValueError, KeyError, TypeError, tarfile.TarError, subprocess.SubprocessError) as error:
        raise SystemExit(f"Inngest workflow error: {type(error).__name__}") from None
