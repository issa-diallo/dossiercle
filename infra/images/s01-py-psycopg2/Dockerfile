ARG PARENT_IMAGE
FROM ${PARENT_IMAGE} AS parent

FROM parent AS verified
RUN --network=none --mount=type=bind,source=.,target=/inputs,readonly <<'SH'
set -eu
python - <<'PY'
from hashlib import sha256
import json
from pathlib import Path
from shutil import copyfile

inputs = Path("/inputs")
pins = json.loads((inputs / "pins.json").read_bytes())
packages = {f"{name}-{pin['version']}.apk": pin for name, pin in pins["packages"].items()}
groups = {
    "build": packages,
    "source": {pins["source"]["file"]: pins["source"]},
    "tools": {pin["filename"]: pin for pin in pins["tools"].values()},
}
for group, archives in groups.items():
    target = Path("/verified") / group
    target.mkdir(parents=True)
    for filename, pin in archives.items():
        data = (inputs / group / filename).read_bytes()
        if len(data) != pin["bytes"] or sha256(data).hexdigest() != pin["sha256"]:
            raise SystemExit(f"Input integrity failure: {filename}")
        (target / filename).write_bytes(data)

runtime = Path("/verified/runtime")
runtime.mkdir()
libpq = f"libpq-{pins['packages']['libpq']['version']}.apk"
copyfile(Path("/verified/build") / libpq, runtime / libpq)
PY
# Each APK carries its own signature. The Alpine index is historical provenance.
apk --no-network --repositories-file /dev/null verify /verified/build/*.apk
SH

FROM parent AS build
ENV PYTHONHASHSEED=0 CFLAGS=-g0
RUN --network=none --mount=type=bind,from=verified,source=/verified,target=/verified,readonly \
    --mount=type=bind,source=pins.json,target=/pins.json,readonly <<'SH'
set -eu
apk --no-network --repositories-file /dev/null add --no-cache --scripts=no /verified/build/*.apk
export SOURCE_DATE_EPOCH="$(python -c 'import json; print(json.load(open("/pins.json"))["sourceDateEpoch"])')"
python -m venv /build-env
/build-env/bin/python -m pip --isolated --disable-pip-version-check install --no-index --no-deps /verified/tools/*.whl
mkdir /source /wheel
tar -xzf /verified/source/*.tar.gz -C /source --strip-components=1
cd /source
# Upstream builds serially and its source setup.cfg keeps static_libpq disabled.
apk info --who-owns /usr/bin/pg_config | grep -Fx "/usr/bin/pg_config is owned by libpq-dev-$(python -c 'import json; print(json.load(open("/pins.json"))["packages"]["libpq-dev"]["version"])')"
test "$(command -v pg_config)" = /usr/bin/pg_config
/build-env/bin/python -m pip --isolated --disable-pip-version-check wheel \
    --no-index --no-deps --no-build-isolation --no-cache-dir --wheel-dir /wheel .
SH

FROM scratch AS wheel
COPY --from=build /wheel/ /

FROM build AS inspect
RUN --network=none --mount=type=bind,source=pins.json,target=/pins.json,readonly <<'SH'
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
from sysconfig import get_config_var
from tempfile import TemporaryDirectory
from zipfile import ZipFile

pins = json.loads(Path("/pins.json").read_bytes())
source = pins["source"]
wheel, = Path("/wheel").glob("*.whl")
tag = "cp312-cp312-linux_x86_64"
distribution = f"psycopg2_binary-{source['version']}"
if wheel.name != f"{distribution}-{tag}.whl":
    raise SystemExit("Unexpected wheel ABI or platform")
dist = f"{distribution}.dist-info"
metadata = f"{dist}/METADATA"
record = f"{dist}/RECORD"
expected_extension = f"psycopg2/_psycopg{get_config_var('EXT_SUFFIX')}"
expected_needed = {"libpq.so.5", "libc.musl-x86_64.so.1"}


def verify_linkage(needed, has_search_path):
    if has_search_path or needed != expected_needed:
        raise ValueError("Unexpected native dependency or search path")


for needed, has_search_path in (
    (expected_needed - {"libpq.so.5"}, False),
    (expected_needed | {"libpq-vendored.so.5"}, False),
    (expected_needed, True),
):
    try:
        verify_linkage(needed, has_search_path)
    except ValueError:
        continue
    raise SystemExit("Invalid psycopg2 linkage accepted")

with ZipFile(wheel) as archive, TemporaryDirectory() as tmp:
    members = archive.infolist()
    names = {member.filename for member in members if not member.is_dir()}
    if len({member.filename for member in members}) != len(members) or any(
        PurePosixPath(name).is_absolute() or ".." in PurePosixPath(name).parts
        or name != str(PurePosixPath(name)) or "\\" in name
        for name in names
    ):
        raise SystemExit("Unsafe or repeated wheel member")

    wheel_info = BytesParser().parsebytes(archive.read(f"{dist}/WHEEL"))
    if wheel_info.get_all("Tag") != [tag] or wheel_info["Root-Is-Purelib"] != "false":
        raise SystemExit("Unexpected WHEEL metadata")
    metadata_contents = archive.read(metadata)
    message = BytesParser().parsebytes(metadata_contents)
    fields = ("Name", "Version", "Requires-Python", "Requires-Dist")
    observed = [f"{key}: {value}" for key in fields for value in message.get_all(key, [])]
    if observed != source["metadata"]:
        raise SystemExit("Unexpected psycopg2-binary metadata")

    record_contents = archive.read(record)
    rows = list(csv.reader(StringIO(record_contents.decode())))
    if {row[0] for row in rows} != names or len(rows) != len(names):
        raise SystemExit("RECORD membership differs from wheel contents")
    elf = {}
    for name, digest, size in rows:
        data = archive.read(name)
        if name == record:
            if digest or size:
                raise SystemExit("Invalid RECORD self-entry")
        else:
            expected = urlsafe_b64encode(sha256(data).digest()).rstrip(b"=").decode()
            if digest != f"sha256={expected}" or size != str(len(data)):
                raise SystemExit("Wheel member integrity failure")
        if data.startswith(b"\x7fELF"):
            if name != expected_extension:
                raise SystemExit("Unexpected ELF member")
            extension = Path(tmp) / "_psycopg.so"
            extension.write_bytes(data)
            dynamic = check_output(["readelf", "-dW", extension], text=True)
            needed = set(re.findall(r"\(NEEDED\).*\[(.*?)\]", dynamic))
            verify_linkage(needed, bool(re.search(r"\((?:RPATH|RUNPATH)\)", dynamic)))
            elf[name] = {"sha256": sha256(data).hexdigest(), "needed": sorted(needed)}
        elif name.endswith(".a") or ".so" in PurePosixPath(name).suffixes:
            raise SystemExit("Unexpected native archive")
    if set(elf) != {expected_extension}:
        raise SystemExit("Missing psycopg2 extension")
    license_file, = message.get_all("License-File", [])
    if license_file != "LICENSE":
        raise SystemExit("Unexpected psycopg2 license declaration")
    notice_path = f"{dist}/licenses/{license_file}"
    notice_hash = sha256(archive.read(notice_path)).hexdigest()
    if notice_hash != source["licenseSha256"]:
        raise SystemExit("Wheel notice differs from pinned source")

proof = {
    "filename": wheel.name, "sha256": sha256(wheel.read_bytes()).hexdigest(),
    "metadataSha256": sha256(metadata_contents).hexdigest(),
    "recordSha256": sha256(record_contents).hexdigest(), "recordMembers": len(names),
    "elf": elf, "notices": {notice_path: notice_hash},
}
Path("/proof/wheel.json").write_text(json.dumps(proof, sort_keys=True) + "\n")
PY
SH

FROM parent AS qualify
RUN --network=none --mount=type=bind,from=verified,source=/verified/runtime,target=/packages,readonly \
    --mount=type=bind,from=wheel,target=/wheel,readonly <<'SH'
set -eu
apk --no-network --repositories-file /dev/null add --no-cache --scripts=no /packages/*.apk
python -m pip --isolated --disable-pip-version-check install --no-index --no-deps --no-cache-dir /wheel/*.whl
SH
COPY --from=inspect /proof/wheel.json /proof/wheel.json
RUN --network=none --mount=type=bind,source=pins.json,target=/pins.json,readonly <<'SH'
set -eu
python - <<'PY'
from hashlib import sha256
from importlib.metadata import version
import json
from pathlib import Path
import platform
import re
from subprocess import check_output
from sysconfig import get_config_var

import psycopg2
from psycopg2 import _psycopg, extensions

pins = json.loads(Path("/pins.json").read_bytes())
parent = pins["parent"]
soabi = get_config_var("SOABI")
if (Path("/etc/alpine-release").read_text().strip() != parent["alpineRelease"]
        or platform.python_version() != parent["tag"][len("python:"):].split("-")[0]
        or platform.machine() != "x86_64" or soabi != "cpython-312-x86_64-linux-musl"):
    raise SystemExit("Unexpected Python/Alpine platform")
if (version("psycopg2-binary") != pins["source"]["version"]
        or psycopg2.__version__.split()[0] != pins["source"]["version"]):
    raise SystemExit("Unexpected psycopg2-binary version")

wheel = json.loads(Path("/proof/wheel.json").read_bytes())
extension = Path(_psycopg.__file__)
extension_name = f"{extension.parent.name}/{extension.name}"
if sha256(extension.read_bytes()).hexdigest() != wheel["elf"][extension_name]["sha256"]:
    raise SystemExit("Loaded extension differs from qualified wheel")

libpq = pins["libpq"]
versions = (psycopg2.__libpq_version__, extensions.libpq_version())
if versions != (libpq["apiVersion"], libpq["apiVersion"]):
    raise SystemExit("Unexpected compiled or runtime libpq version")
mapped = {
    line.split(maxsplit=5)[-1]
    for line in Path("/proc/self/maps").read_text().splitlines()
    if re.search(r"/libpq[^/]*\.so", line)
}
if mapped != {libpq["path"]}:
    raise SystemExit("Unexpected loaded libpq paths")
package_id = f"libpq-{pins['packages']['libpq']['version']}"
owner = check_output(["apk", "info", "--who-owns", libpq["path"]], text=True).strip()
if (owner != f"{libpq['path']} is owned by {package_id}"
        or sha256(Path(libpq["path"]).read_bytes()).hexdigest() != libpq["sha256"]):
    raise SystemExit("Loaded libpq differs from pinned Alpine package")

proof = {"libpq": libpq, "owner": package_id, "compiledLibpq": versions[0], "loadedLibpq": versions[1], "soabi": soabi}
Path("/proof/native.json").write_text(json.dumps(proof, sort_keys=True) + "\n")
PY
SH
