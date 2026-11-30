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
apk_names = {name: f"{name}-{pin['version']}.apk" for name, pin in pins["packages"].items()}
groups = {
    "build": {filename: pins["packages"][name] for name, filename in apk_names.items()},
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
for name in pins["libraries"]:
    filename = apk_names[name]
    copyfile(Path("/verified/build") / filename, runtime / filename)
PY
# Package archives carry their own signatures. The preflight index is provenance only.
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
/build-env/bin/python -m pip --isolated --disable-pip-version-check wheel \
    --no-index --no-deps --no-build-isolation --no-cache-dir --wheel-dir /wheel .
SH

FROM scratch AS wheel
COPY --from=build /wheel/ /

FROM build AS inspect
RUN --network=none --mount=type=bind,source=pins.json,target=/pins.json,readonly <<'SH'
set -eu
mkdir /proof
python - <<'PYTHON'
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
version = pins["source"]["version"]
wheel, = Path("/wheel").glob("*.whl")
if wheel.name != f"lxml-{version}-cp312-cp312-linux_x86_64.whl":
    raise SystemExit("Unexpected wheel ABI or platform")
dist = f"lxml-{version}.dist-info"
metadata = f"{dist}/METADATA"
record = f"{dist}/RECORD"
musl = {"libc.musl-x86_64.so.1"}
expected_needed = {
    "_elementpath": musl,
    "builder": musl,
    "etree": musl | {"libxml2.so.2", "libxslt.so.1", "libexslt.so.0"},
    "objectify": musl | {"libxml2.so.2"},
    "sax": musl,
    "html/_difflib": musl,
    "html/diff": musl,
}
expected_elf = {
    f"lxml/{module}{get_config_var('EXT_SUFFIX')}": module for module in expected_needed
}


def check_linkage(module, needed, search_path):
    if search_path or needed != expected_needed[module]:
        raise ValueError("Unexpected native dependency or search path")


# These fixtures exercise rejection of static, renamed and relocated library links.
for needed, search_path in (
    (musl, False),
    (expected_needed["etree"] | {"libxml2-renamed.so.2"}, False),
    (expected_needed["etree"], True),
):
    try:
        check_linkage("etree", needed, search_path)
    except ValueError:
        continue
    raise SystemExit("Invalid etree linkage accepted")

proof = {"wheel": {"filename": wheel.name, "sha256": sha256(wheel.read_bytes()).hexdigest()}}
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
    if wheel_info.get_all("Tag") != ["cp312-cp312-linux_x86_64"] or wheel_info["Root-Is-Purelib"] != "false":
        raise SystemExit("Unexpected WHEEL metadata")

    message = BytesParser().parsebytes(archive.read(metadata))
    fields = ("Name", "Version", "Requires-Python", "Requires-Dist")
    observed = {f"{key}: {value}" for key in fields for value in message.get_all(key, [])}
    if observed != set(pins["source"]["metadata"]) or any(
        len(message.get_all(key, [])) != 1 for key in fields[:-1]
    ):
        raise SystemExit("lxml package metadata changed")

    rows = list(csv.reader(StringIO(archive.read(record).decode())))
    if {row[0] for row in rows} != names or len(rows) != len(names):
        raise SystemExit("RECORD membership differs from wheel contents")
    inventory = {}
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
            module = expected_elf.get(name)
            if module is None:
                raise SystemExit("Unexpected ELF member")
            extension = Path(tmp) / "extension.so"
            extension.write_bytes(data)
            dynamic = check_output(["readelf", "-dW", extension], text=True)
            needed = set(re.findall(r"\(NEEDED\).*\[(.*?)\]", dynamic))
            check_linkage(module, needed, bool(re.search(r"\((?:RPATH|RUNPATH)\)", dynamic)))
            inventory[name] = {"sha256": sha256(data).hexdigest(), "needed": sorted(needed)}
        elif name.endswith(".a") or ".so" in PurePosixPath(name).suffixes:
            raise SystemExit("Unexpected native archive")
    if inventory.keys() != expected_elf.keys():
        raise SystemExit("Incomplete lxml extension inventory")
    notices = {
        name: sha256(archive.read(f"{dist}/licenses/{name}")).hexdigest()
        for name in ("LICENSE.txt", "LICENSES.txt")
    }
    proof.update(elf=inventory, notices=notices, metadataSha256=sha256(archive.read(metadata)).hexdigest())
Path("/proof/wheel.json").write_text(json.dumps(proof, sort_keys=True) + "\n")
PYTHON
SH

FROM parent AS runtime
RUN --network=none --mount=type=bind,from=verified,source=/verified/runtime,target=/packages,readonly \
    --mount=type=bind,from=wheel,target=/wheel,readonly <<'SH'
set -eu
apk --no-network --repositories-file /dev/null add --no-cache --scripts=no /packages/*.apk
python -m pip --isolated --disable-pip-version-check install --no-index --no-deps --no-cache-dir /wheel/*.whl
SH

FROM runtime AS native
RUN --network=none --mount=type=bind,from=inspect,source=/proof,target=/build-proof,readonly \
    --mount=type=bind,source=pins.json,target=/pins.json,readonly <<'SH'
set -eu
mkdir /proof
python - <<'PYTHON'
from hashlib import sha256
from importlib import import_module
import json
from pathlib import Path
import platform
import re
from subprocess import check_output
from sysconfig import get_config_var

from lxml import etree, objectify

pins = json.loads(Path("/pins.json").read_bytes())
parent = pins["parent"]
if (Path("/etc/alpine-release").read_text().strip() != parent["alpineRelease"]
        or platform.python_version() != parent["tag"][len("python:"):].split("-")[0]
        or platform.machine() != "x86_64" or not get_config_var("SOABI").endswith("linux-musl")):
    raise SystemExit("Unexpected Python/Alpine platform")
if ".".join(map(str, etree.LXML_VERSION[:3])) != pins["source"]["version"]:
    raise SystemExit("Unexpected lxml version")

wheel = json.loads(Path("/build-proof/wheel.json").read_bytes())
for name, record in wheel["elf"].items():
    module = import_module(name.split(".", 1)[0].replace("/", "."))
    if sha256(Path(module.__file__).read_bytes()).hexdigest() != record["sha256"]:
        raise SystemExit("Loaded extension differs from qualified wheel")

version_pairs = {
    "libxml2": (etree.LIBXML_COMPILED_VERSION, etree.LIBXML_VERSION),
    "libxslt": (etree.LIBXSLT_COMPILED_VERSION, etree.LIBXSLT_VERSION),
}
for package, pair in version_pairs.items():
    version = tuple(map(int, pins["packages"][package]["version"].split("-")[0].split(".")))
    if pair != (version, version):
        raise SystemExit(f"Unexpected compiled or runtime {package} version")

fixture = etree.fromstring(b"<rows><row>alpha</row><row>beta</row></rows>")
if fixture.xpath("string(row[2])") != "beta" or int(objectify.fromstring(b"<count>2</count>")) != 2:
    raise SystemExit("Synthetic parsing and XPath failed")
xslt = etree.XML(b"""<xsl:stylesheet version="1.0"
    xmlns:xsl="http://www.w3.org/1999/XSL/Transform"
    xmlns:exsl="http://exslt.org/common">
  <xsl:output method="text"/>
  <xsl:template match="/">
    <xsl:variable name="nodes"><count><xsl:value-of select="count(rows/row)"/></count></xsl:variable>
    <xsl:value-of select="exsl:node-set($nodes)/count"/>
  </xsl:template>
</xsl:stylesheet>""")
if str(etree.XSLT(xslt)(fixture)) != "2":
    raise SystemExit("Synthetic XSLT with EXSLT failed")

mapped = {
    line.split(maxsplit=5)[-1]
    for line in Path("/proc/self/maps").read_text().splitlines()
    if re.search(r"/lib(?:xml2|xslt|exslt)[^/]*\.so", line)
}
expected = {path for libraries in pins["libraries"].values() for path in libraries}
if mapped != expected:
    raise SystemExit("Unexpected loaded library paths")
for package, libraries in pins["libraries"].items():
    package_id = f"{package}-{pins['packages'][package]['version']}"
    for path, digest in libraries.items():
        owner = check_output(["apk", "info", "--who-owns", path], text=True).strip()
        if not owner.endswith(f" is owned by {package_id}") or sha256(Path(path).read_bytes()).hexdigest() != digest:
            raise SystemExit("Loaded library differs from pinned Alpine package")

Path("/proof/native.json").write_text(json.dumps({
    "libraries": pins["libraries"], "versions": version_pairs, "syntheticXmlXslt": "PASS",
}, sort_keys=True) + "\n")
PYTHON
SH

FROM scratch AS qualify
COPY --from=inspect /proof/wheel.json /
COPY --from=native /proof/native.json /
