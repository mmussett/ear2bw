#!/usr/bin/env python3
# SPDX-License-Identifier: Apache-2.0
"""
ear2bw - convert a TIBCO BusinessWorks 6 EAR back into importable Business Studio projects.

For every module JAR inside the EAR this tool:
  * extracts it into <out>/<Bundle-SymbolicName>/ (dropping Maven build metadata),
  * decompiles any compiled Java classes into src/ (Vineflower), removing the .class files,
  * restores design-time versions (x.y.z.<timestamp> -> x.y.z.qualifier) in MANIFEST.MF,
  * generates any missing Eclipse/Studio project files (.project, .config, build.properties,
    .settings, .classpath) so the folder imports with File > Import > Existing Studio Projects.

It also rebuilds the application project (<app>.application) from the EAR's META-INF and,
when the EAR's poms reference a parent POM that is not in the archive, a minimal parent
project so the Maven (bw6-maven-plugin) build can be resolved.

Only the Python standard library is needed. Java decompilation needs a JDK/JRE and the
Vineflower jar (looked for in ./tools next to this script, or pass --decompiler).
"""

from __future__ import annotations

import argparse
import io
import os
import posixpath
import re
import shutil
import struct
import subprocess
import sys
import tempfile
import uuid
import zipfile
from dataclasses import dataclass, field
from pathlib import Path

TOOL = "ear2bw"

# Manifest headers added by the build (Maven/Ant/bnd) that do not belong in source.
BUILD_ONLY_HEADERS = {
    "archiver-version", "built-by", "created-by", "build-jdk", "build-jdk-spec",
    "ant-version", "tool", "bnd-lastmodified", "bnd-version",
}
# Headers whose values are comma separated clause lists (written one clause per line, PDE style).
LIST_HEADERS = {
    "require-capability", "provide-capability", "import-package", "export-package",
    "require-bundle", "bundle-classpath", "dynamicimport-package",
}
# Standard BW6 module special folders (.config kind -> folder).
MODULE_FOLDERS = [
    ("wsdl", "Service Descriptors"),
    ("com.tibco.bw.process.folder", "Processes"),
    ("com.tibco.amx.zion.resource", "Resources"),
    ("com.tibco.amx.zion.schema", "Schemas"),
    ("com.tibco.bw.module.folder", "META-INF"),
]
OPTIONAL_MODULE_FOLDERS = [
    ("com.tibco.amx.zion.policy", "Policies"),
    ("bwtf", "Tests"),
]
TIMESTAMP_QUALIFIER = re.compile(r"^(\d+\.\d+\.\d+)\.(\d{8,})$")


# --------------------------------------------------------------------------------------
# Small helpers
# --------------------------------------------------------------------------------------

class Report:
    def __init__(self) -> None:
        self.lines: list[str] = []
        self.warnings: list[str] = []

    def info(self, msg: str) -> None:
        print(msg)
        self.lines.append(msg)

    def warn(self, msg: str) -> None:
        print(f"WARNING: {msg}", file=sys.stderr)
        self.warnings.append(msg)


def safe_member_path(name: str) -> str | None:
    """Return a normalised relative POSIX path for a zip member, or None if it escapes the root."""
    name = name.replace("\\", "/")
    if name.startswith("/") or re.match(r"^[A-Za-z]:", name):
        return None
    norm = posixpath.normpath(name)
    if norm == "." or norm.startswith("../") or norm == "..":
        return None
    return norm


def write_text(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    # Studio/Eclipse metadata files are conventionally LF-terminated; keep bytes stable.
    path.write_bytes(text.encode("utf-8"))


def emf_id() -> str:
    """An id in the style Studio writes into .config (EMF base64 UUID)."""
    import base64
    raw = base64.urlsafe_b64encode(uuid.uuid4().bytes).decode("ascii").rstrip("=")
    return "_" + raw


def xml_escape(s: str) -> str:
    return (s.replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")
             .replace('"', "&quot;"))


def to_qualifier(version: str) -> str:
    m = TIMESTAMP_QUALIFIER.match(version.strip())
    return f"{m.group(1)}.qualifier" if m else version.strip()


# --------------------------------------------------------------------------------------
# MANIFEST.MF
# --------------------------------------------------------------------------------------

def parse_manifest(text: str) -> list[list[str]]:
    headers: list[list[str]] = []
    for raw in text.replace("\r\n", "\n").replace("\r", "\n").split("\n"):
        if raw.startswith(" "):
            if headers:
                headers[-1][1] += raw[1:]
            continue
        if not raw.strip():
            continue
        key, _, value = raw.partition(":")
        headers.append([key.strip(), value[1:] if value.startswith(" ") else value])
    return headers


def manifest_get(headers: list[list[str]], key: str) -> str | None:
    for k, v in headers:
        if k.lower() == key.lower():
            return v.strip()
    return None


def split_clauses(value: str) -> list[str]:
    """Split on top-level commas (ignoring commas inside double quotes)."""
    out, cur, quoted = [], [], False
    for ch in value:
        if ch == '"':
            quoted = not quoted
        if ch == "," and not quoted:
            out.append("".join(cur).strip())
            cur = []
        else:
            cur.append(ch)
    if "".join(cur).strip():
        out.append("".join(cur).strip())
    return out


def _wrap72(line: str) -> list[str]:
    """Wrap a physical line with 72-byte continuation lines, but only when it is long enough
    to trip java.util.jar.Manifest's 512-byte line buffer. Shorter lines are left intact,
    matching how Business Studio writes MANIFEST.MF (one clause per line, unwrapped)."""
    data = line.encode("utf-8")
    if len(data) <= 500:
        return [line]
    parts, first, i = [], True, 0
    while i < len(data):
        width = 72 if first else 71
        chunk = data[i:i + width]
        # Do not split a multi-byte UTF-8 sequence.
        while chunk and (data[i + len(chunk) - 1] & 0xC0) == 0x80 and i + len(chunk) < len(data) \
                and (data[i + len(chunk)] & 0xC0) == 0x80:
            chunk = chunk[:-1]
        parts.append(("" if first else " ") + chunk.decode("utf-8"))
        i += len(chunk)
        first = False
    return parts


def format_manifest(headers: list[list[str]]) -> str:
    ordered = sorted(headers, key=lambda h: 0 if h[0].lower() == "manifest-version" else 1)
    out: list[str] = []
    for key, value in ordered:
        if key.lower() in LIST_HEADERS:
            clauses = split_clauses(value)
            for idx, clause in enumerate(clauses):
                text = f"{key}: {clause}" if idx == 0 else f" {clause}"
                if idx < len(clauses) - 1:
                    text += ","
                out.extend(_wrap72(text))
        else:
            out.extend(_wrap72(f"{key}: {value}"))
    return "\n".join(out) + "\n"


def provided_module_version(headers: list[list[str]], symbolic_name: str) -> str | None:
    """The module version a BW module advertises to dependants, from its own
    Provide-Capability: com.tibco.bw.module; name="<sym>"; version:Version="x.y.z"."""
    for clause in split_clauses(manifest_get(headers, "Provide-Capability") or ""):
        if not clause.startswith("com.tibco.bw.module"):
            continue
        name = re.search(r'\bname\s*=\s*"([^"]+)"', clause)
        ver = re.search(r'\bversion(?::Version)?\s*=\s*"([^"]+)"', clause)
        if name and ver and name.group(1) == symbolic_name:
            parts = (ver.group(1).split(".") + ["0", "0"])[:3]
            return ".".join(parts)
    return None


def required_modules(headers: list[list[str]]) -> list[tuple[str, str | None]]:
    """(name, version) for each com.tibco.bw.module requirement in Require-Capability."""
    out = []
    for clause in split_clauses(manifest_get(headers, "Require-Capability") or ""):
        if clause.startswith("com.tibco.bw.module"):
            name = re.search(r"\(name=([^)]+)\)", clause)
            ver = re.search(r"\(version=([^)]+)\)", clause)
            if name:
                out.append((name.group(1), ver.group(1) if ver else None))
    return out


def base_version(version: str) -> str:
    return ".".join((version.split(".") + ["0", "0"])[:3])


def sourceify_manifest(text: str) -> tuple[str, list[list[str]]]:
    headers = [h for h in parse_manifest(text) if h[0].lower() not in BUILD_ONLY_HEADERS]
    for h in headers:
        if h[0].lower() == "bundle-version":
            h[1] = to_qualifier(h[1])
    return format_manifest(headers), headers


# --------------------------------------------------------------------------------------
# Java class inspection
# --------------------------------------------------------------------------------------

def class_info(data: bytes) -> tuple[str, int] | None:
    """Return (internal binary name, class-file major version) by reading the constant pool."""
    if len(data) < 10 or data[:4] != b"\xca\xfe\xba\xbe":
        return None
    major = struct.unpack(">H", data[6:8])[0]
    count = struct.unpack(">H", data[8:10])[0]
    cp: list = [None] * count
    i, idx = 10, 1
    try:
        while idx < count:
            tag = data[i]
            if tag == 1:
                ln = struct.unpack(">H", data[i + 1:i + 3])[0]
                cp[idx] = data[i + 3:i + 3 + ln].decode("utf-8", "replace")
                i += 3 + ln
            elif tag == 7:
                cp[idx] = ("class", struct.unpack(">H", data[i + 1:i + 3])[0])
                i += 3
            elif tag in (3, 4):
                i += 5
            elif tag in (5, 6):
                i += 9
                idx += 1
            elif tag in (8, 16, 19, 20):
                i += 3
            elif tag in (9, 10, 11, 12, 17, 18):
                i += 5
            elif tag == 15:
                i += 4
            else:
                return None
            idx += 1
        this_class = struct.unpack(">H", data[i + 2:i + 4])[0]
        entry = cp[this_class]
        return cp[entry[1]], major
    except (IndexError, struct.error, TypeError):
        return None


def java_ee_name(major: int) -> str:
    if major <= 52:
        return f"JavaSE-1.{max(major - 44, 1)}"
    return f"JavaSE-{major - 44}"


def java_level(ee: str) -> str:
    return ee.split("-", 1)[1]


# --------------------------------------------------------------------------------------
# Project file generation
# --------------------------------------------------------------------------------------

MODULE_BUILDERS = [
    "org.eclipse.pde.ManifestBuilder",
    "org.eclipse.pde.SchemaBuilder",
    "com.tibco.bw.ManifestBuilder",
    "com.tibco.bw.ProcessBuilder",
    "com.tibco.bw.ActivityReportBuilder",
    "com.tibco.zion.dc.builder.ModulePropertyBuilder",
    "com.tibco.xpd.validation.validationBuilder",
    "com.tibco.bw.ValidationBuilder",
    "com.tibco.bw.rest.binding.builder.RestBindingBuilder",
    "com.tibco.bw.rest.RestSchemaBuilder",
]
MODULE_NATURES = [
    "org.eclipse.pde.PluginNature",
    "com.tibco.bw.design.bwNature",
    "com.tibco.xpd.resources.xpdNature",
]
JAVA_BUILDER = "org.eclipse.jdt.core.javabuilder"
JAVA_NATURE = "org.eclipse.jdt.core.javanature"
M2E_BUILDER = "org.eclipse.m2e.core.maven2Builder"
M2E_NATURE = "org.eclipse.m2e.core.maven2Nature"


def render_project(name: str, builders: list[str], natures: list[str],
                   references: list[str] | None = None) -> str:
    b = "".join(
        f"\t\t<buildCommand>\n\t\t\t<name>{x}</name>\n\t\t\t<arguments>\n\t\t\t</arguments>\n\t\t</buildCommand>\n"
        for x in builders)
    n = "".join(f"\t\t<nature>{x}</nature>\n" for x in natures)
    p = "".join(f"\t\t<project>{xml_escape(x)}</project>\n" for x in references or [])
    return ('<?xml version="1.0" encoding="UTF-8"?>\n<projectDescription>\n'
            f"\t<name>{xml_escape(name)}</name>\n\t<comment></comment>\n\t<projects>\n{p}\t</projects>\n"
            f"\t<buildSpec>\n{b}\t</buildSpec>\n\t<natures>\n{n}\t</natures>\n</projectDescription>\n")


def module_dependencies(headers: list[list[str]], own_name: str) -> list[str]:
    """Names of the modules/bundles this module depends on (Require-Capability com.tibco.bw.module
    and Require-Bundle), in manifest order. Studio records these as Eclipse project references
    in .project, and only searches referenced projects for shared resources."""
    names = [name for name, _ in required_modules(headers)]
    for clause in split_clauses(manifest_get(headers, "Require-Bundle") or ""):
        names.append(clause.split(";", 1)[0].strip())
    out: list[str] = []
    for n in names:
        if n and n != own_name and n not in out:
            out.append(n)
    return out


def ensure_project_entries(project_xml: str, builders_first: list[str], builders_last: list[str],
                           natures: list[str]) -> str:
    """Add missing builders/natures to an existing .project without reformatting it."""
    for b in builders_first:
        if f"<name>{b}</name>" not in project_xml:
            block = (f"\t\t<buildCommand>\n\t\t\t<name>{b}</name>\n\t\t\t<arguments>\n"
                     f"\t\t\t</arguments>\n\t\t</buildCommand>\n")
            project_xml = re.sub(r"(<buildSpec>\s*\n)", lambda m: m.group(1) + block, project_xml, count=1)
    for b in builders_last:
        if f"<name>{b}</name>" not in project_xml:
            block = (f"\t\t<buildCommand>\n\t\t\t<name>{b}</name>\n\t\t\t<arguments>\n"
                     f"\t\t\t</arguments>\n\t\t</buildCommand>\n")
            project_xml = re.sub(r"(\s*</buildSpec>)", lambda m: "\n" + block.rstrip("\n") + m.group(1),
                                 project_xml, count=1)
    for n in natures:
        if f"<nature>{n}</nature>" not in project_xml:
            project_xml = re.sub(r"(\s*</natures>)", lambda m: f"\n\t\t<nature>{n}</nature>" + m.group(1),
                                 project_xml, count=1)
    return project_xml


def render_config(project_id: str, folders: list[tuple[str, str]], module: bool) -> str:
    assets = ""
    if module:
        assets = "".join(f'  <config:assetTypes id="{a}"/>\n' for a in (
            "com.tibco.xpd.asset.wsdl", "com.tibco.bw.process.asset",
            "com.tibco.amx.zion.resource.asset", "com.tibco.amx.zion.schema.asset"))
    fl = "".join(f'    <config:folder id="{emf_id()}" kind="{k}" location="{xml_escape(loc)}"/>\n'
                 for k, loc in folders)
    return ('<?xml version="1.0" encoding="UTF-8"?>\n'
            '<config:ProjectConfig xmlns:config="http://www.tibco.com/XPD/projectConfig">\n'
            f'  <projectDetails id="{xml_escape(project_id)}">\n    <globalDestinations/>\n  </projectDetails>\n'
            f"{assets}  <config:specialFolders>\n{fl}  </config:specialFolders>\n</config:ProjectConfig>\n")


def config_project_id(name: str) -> str:
    return "com.example." + re.sub(r"[^a-z0-9_]", "", name.lower())


def parse_build_properties(text: str) -> list[tuple[str, list[str]]]:
    """Parse build.properties into ordered (key, [values]) keeping comma-list semantics."""
    logical, buf = [], ""
    for line in text.replace("\r\n", "\n").split("\n"):
        stripped = line.rstrip()
        if not buf and (not stripped or stripped.lstrip().startswith(("#", "!"))):
            continue
        if stripped.endswith("\\"):
            buf += stripped[:-1].strip()
            continue
        buf += stripped.strip()
        logical.append(buf)
        buf = ""
    if buf:
        logical.append(buf)
    props = []
    for entry in logical:
        m = re.match(r"^([^=:\s]+)\s*[=:]\s*(.*)$", entry)
        if m:
            props.append((m.group(1), [v.strip() for v in m.group(2).split(",") if v.strip()]))
    return props


def format_build_properties(props: list[tuple[str, list[str]]]) -> str:
    out = []
    for key, values in props:
        if len(values) <= 1:
            out.append(f"{key} = {values[0] if values else ''}")
        else:
            pad = " " * (len(key) + 3)
            out.append(f"{key} = " + (",\\\n" + pad).join(values))
    return "\n".join(out) + "\n"


# --------------------------------------------------------------------------------------
# Conversion
# --------------------------------------------------------------------------------------

@dataclass
class Module:
    symbolic_name: str
    jar_name: str
    version: str
    kind: str                  # "application" | "shared" | "plugin"
    project_dir: Path
    java_major: int | None = None
    java_packages: set[str] = field(default_factory=set)
    decompiled: int = 0
    failed_classes: list[str] = field(default_factory=list)
    generated: list[str] = field(default_factory=list)
    source_version: str = ""   # Bundle-Version written to the source MANIFEST.MF
    headers: list = field(default_factory=list)


class Converter:
    def __init__(self, args: argparse.Namespace) -> None:
        self.args = args
        self.out: Path = args.output.resolve()
        # Paths to show the user. When ear2bw runs in a container, the wrapper scripts set
        # these to the host paths behind the /ear and /out mounts; they only affect messages.
        self.display_out = os.environ.get("EAR2BW_DISPLAY_OUTPUT") or str(self.out)
        self.display_ear = os.environ.get("EAR2BW_DISPLAY_EAR") or str(args.ear.resolve())
        self.report = Report()
        self.modules: list[Module] = []

    # ---- entry point -------------------------------------------------------------------

    def run(self) -> int:
        ear_path: Path = self.args.ear.resolve()
        if not zipfile.is_zipfile(ear_path):
            print(f"error: {self.display_ear} is not a zip/EAR file", file=sys.stderr)
            return 2
        if self.out.exists() and any(self.out.iterdir()) and not self.args.force:
            print(f"error: output directory {self.display_out} is not empty (use --force to write into it)",
                  file=sys.stderr)
            return 2
        self.out.mkdir(parents=True, exist_ok=True)

        self.decompiler = self._find_decompiler()

        with zipfile.ZipFile(ear_path) as ear:
            self.report.info(f"EAR: {ear_path.name}")
            for info in ear.infolist():
                name = safe_member_path(info.filename)
                if name is None:
                    self.report.warn(f"skipping unsafe EAR entry {info.filename!r}")
                    continue
                if "/" not in name and name.lower().endswith(".jar"):
                    self._convert_module(name, ear.read(info))
                elif not info.is_dir() and not name.startswith("META-INF/"):
                    self.report.warn(f"EAR entry {name} is not a module and was not converted")
            app_dir = self._convert_application(ear)

        self._check_module_dependencies()
        self._generate_parent_poms()
        if self.args.verify_java:
            self._verify_java()
        self._write_report(ear_path, app_dir)
        print()
        print(f"Done. Import into Business Studio with File > Import > General > "
              f"Existing Studio Projects into Workspace, root directory: {self.display_out}")
        if self.report.warnings:
            print(f"{len(self.report.warnings)} warning(s); see {TOOL}-report.txt in {self.display_out}")
        return 0

    # ---- decompiler --------------------------------------------------------------------

    def _find_decompiler(self) -> Path | None:
        if self.args.decompiler:
            p = self.args.decompiler.resolve()
            if not p.is_file():
                raise SystemExit(f"error: decompiler jar {p} not found")
            return p
        here = Path(__file__).resolve().parent
        for d in (here / "tools", here):
            found = sorted(d.glob("vineflower*.jar"))
            if found:
                return found[-1]
        return None

    # ---- modules -----------------------------------------------------------------------

    def _convert_module(self, jar_name: str, data: bytes) -> None:
        with zipfile.ZipFile(io.BytesIO(data)) as jar:
            try:
                mf_text = jar.read("META-INF/MANIFEST.MF").decode("utf-8", "replace")
            except KeyError:
                self.report.warn(f"{jar_name}: no META-INF/MANIFEST.MF; not a BW module, skipped")
                return
            headers = parse_manifest(mf_text)
            sym = (manifest_get(headers, "Bundle-SymbolicName") or Path(jar_name).stem).split(";")[0].strip()
            version = manifest_get(headers, "Bundle-Version") or "1.0.0.qualifier"
            if manifest_get(headers, "TIBCO-BW-ApplicationModule"):
                kind = "application"
            elif manifest_get(headers, "TIBCO-BW-SharedModule"):
                kind = "shared"
            else:
                kind = "plugin"
            pdir = self.out / sym
            mod = Module(sym, jar_name, version, kind, pdir)
            self.modules.append(mod)
            self.report.info(f"\n[{kind} module] {sym} {to_qualifier(version)}  <- {jar_name}")

            class_entries: list[tuple[str, bytes]] = []
            for info in jar.infolist():
                name = safe_member_path(info.filename)
                if name is None:
                    self.report.warn(f"{jar_name}: skipping unsafe entry {info.filename!r}")
                    continue
                if name == "META-INF/maven" or name.startswith("META-INF/maven/"):
                    continue  # Maven packaging metadata; pom.xml is already at the project root
                target = pdir / name
                if info.is_dir():
                    target.mkdir(parents=True, exist_ok=True)
                    continue
                payload = jar.read(info)
                if name.endswith(".class") and not name.startswith("lib/"):
                    class_entries.append((name, payload))
                    continue
                target.parent.mkdir(parents=True, exist_ok=True)
                target.write_bytes(payload)

        new_mf, headers = sourceify_manifest(mf_text)
        # bw6-maven-plugin stamps the pom version into Bundle-Version at build time, but the
        # module's Provide-Capability keeps the design-time version that dependants require
        # (Studio matches Require-Capability filters against the project's Bundle-Version).
        provided = provided_module_version(headers, sym)
        bundle = manifest_get(headers, "Bundle-Version") or ""
        if provided and provided != base_version(bundle):
            for h in headers:
                if h[0].lower() == "bundle-version":
                    h[1] = f"{provided}.qualifier"
            new_mf = format_manifest(headers)
            self.report.info(f"  Bundle-Version {bundle} -> {provided}.qualifier "
                             f"(design-time version from Provide-Capability; pom.xml keeps the build version)")
        mod.source_version = manifest_get(headers, "Bundle-Version") or ""
        mod.headers = headers
        write_text(pdir / "META-INF" / "MANIFEST.MF", new_mf)

        if class_entries:
            self._handle_java(mod, class_entries, headers)
        self._ensure_module_project_files(mod, headers)

    def _handle_java(self, mod: Module, entries: list[tuple[str, bytes]], headers) -> None:
        pdir = mod.project_dir
        roots: set[str] = set()
        with tempfile.TemporaryDirectory(prefix="ear2bw-") as tmp:
            cls_dir = Path(tmp) / "classes"
            for name, payload in entries:
                info = class_info(payload)
                if info is None:
                    self.report.warn(f"{mod.symbolic_name}: {name} is not a valid class file; copied as-is")
                    (pdir / name).parent.mkdir(parents=True, exist_ok=True)
                    (pdir / name).write_bytes(payload)
                    continue
                binary, major = info
                mod.java_major = max(mod.java_major or 0, major)
                expected = binary + ".class"
                root = name[: -len(expected)].rstrip("/") if name.endswith(expected) else ""
                if not name.endswith(expected):
                    self.report.warn(f"{mod.symbolic_name}: {name} declares class {binary}; "
                                     f"placing it by its declared package")
                roots.add(root)
                if "/" in binary:
                    mod.java_packages.add(binary.split("/", 1)[0])
                out = cls_dir / expected
                out.parent.mkdir(parents=True, exist_ok=True)
                out.write_bytes(payload)

            # Non-class resources that lived in the Java package tree belong in src/ too.
            src = pdir / "src"
            src.mkdir(parents=True, exist_ok=True)
            for root in roots:
                for top in mod.java_packages:
                    tree = pdir / root / top if root else pdir / top
                    if tree.is_dir():
                        for f in sorted(tree.rglob("*")):
                            if f.is_file():
                                dest = src / f.relative_to(pdir / root if root else pdir)
                                dest.parent.mkdir(parents=True, exist_ok=True)
                                shutil.move(str(f), dest)
                        shutil.rmtree(tree, ignore_errors=True)
                if root:
                    # e.g. bin/ or target/classes/ that only held compiled output
                    rp = pdir / root
                    if rp.is_dir() and not any(p.is_file() for p in rp.rglob("*")):
                        shutil.rmtree(rp, ignore_errors=True)

            self._decompile(mod, cls_dir, src)

    def _decompile(self, mod: Module, cls_dir: Path, src: Path) -> None:
        n_classes = sum(1 for p in cls_dir.rglob("*.class") if "$" not in p.name)
        if self.decompiler is None:
            self.report.warn(
                f"{mod.symbolic_name}: {n_classes} class(es) found but no decompiler jar; the .class files "
                f"were copied to {TOOL}-classes/ instead. Get one with: mvn dependency:copy "
                f"-Dartifact=org.vineflower:vineflower:1.11.1 -DoutputDirectory=tools")
            shutil.copytree(cls_dir, mod.project_dir / f"{TOOL}-classes", dirs_exist_ok=True)
            return
        libs = sorted((mod.project_dir / "lib").glob("*.jar")) if (mod.project_dir / "lib").is_dir() else []
        cmd = [self.args.java, "-jar", str(self.decompiler),
               "-dgs=1", "-ind=    ", "-log=WARN"]
        cmd += [f"-e={lib}" for lib in libs]
        cmd += [str(cls_dir), str(src)]
        self.report.info(f"  decompiling {n_classes} class(es) with {self.decompiler.name}")
        proc = subprocess.run(cmd, capture_output=True, text=True)
        if proc.returncode != 0:
            self.report.warn(f"{mod.symbolic_name}: decompiler exited with {proc.returncode}:\n"
                             f"{proc.stdout}\n{proc.stderr}")
        java_files = sorted(src.rglob("*.java"))
        mod.decompiled = len(java_files)
        for jf in java_files:
            text = jf.read_text(encoding="utf-8", errors="replace")
            if "$VF: Couldn't be decompiled" in text or "<unrepresentable>" in text:
                mod.failed_classes.append(jf.relative_to(src).as_posix())
        for jf in java_files:
            self.report.info(f"    src/{jf.relative_to(src).as_posix()}")
        if mod.failed_classes:
            self.report.warn(f"{mod.symbolic_name}: methods that could not be fully decompiled in: "
                             + ", ".join(mod.failed_classes) + " (search for '$VF:' comments)")
        missing = {p.relative_to(cls_dir).with_suffix(".java").as_posix()
                   for p in cls_dir.rglob("*.class") if "$" not in p.name} - \
                  {p.relative_to(src).as_posix() for p in java_files}
        if missing:
            self.report.warn(f"{mod.symbolic_name}: no source produced for: {', '.join(sorted(missing))}")

    def _ensure_module_project_files(self, mod: Module, headers) -> None:
        pdir, name = mod.project_dir, mod.symbolic_name
        is_java = (pdir / "src").is_dir() and any((pdir / "src").rglob("*.java"))
        has_pom = (pdir / "pom.xml").is_file()

        # Special folders Studio expects to exist.
        for _, folder in MODULE_FOLDERS:
            (pdir / folder).mkdir(parents=True, exist_ok=True)

        # .project
        proj = pdir / ".project"
        natures = list(MODULE_NATURES) + ([JAVA_NATURE] if is_java else []) + ([M2E_NATURE] if has_pom else [])
        if not proj.exists():
            builders = ([JAVA_BUILDER] if is_java else []) + MODULE_BUILDERS + ([M2E_BUILDER] if has_pom else [])
            # Without project references Studio cannot find shared resources in dependency
            # modules ("configured with non-existing shared resource", "HttpConnector ... does
            # not exist in the BusinessWorks Module"), so list every declared dependency.
            refs = module_dependencies(headers, name)
            write_text(proj, render_project(name, builders, natures, refs))
            mod.generated.append(".project" + (f" (references: {', '.join(refs)})" if refs else ""))
        else:
            text = proj.read_text(encoding="utf-8")
            m = re.search(r"<name>([^<]*)</name>", text)
            if m and m.group(1) != name:
                self.report.warn(f"{name}: .project names the project {m.group(1)!r} "
                                 f"(differs from Bundle-SymbolicName)")
            if is_java:
                new = ensure_project_entries(text, [JAVA_BUILDER], [], [JAVA_NATURE])
                if new != text:
                    write_text(proj, new)
                    mod.generated.append(".project (added Java nature)")

        # .config
        if not (pdir / ".config").exists():
            folders = list(MODULE_FOLDERS) + [f for f in OPTIONAL_MODULE_FOLDERS if (pdir / f[1]).is_dir()]
            write_text(pdir / ".config", render_config(config_project_id(name), folders, module=True))
            mod.generated.append(".config")

        # .settings
        pde = pdir / ".settings" / "org.eclipse.pde.core.prefs"
        if not pde.exists():
            write_text(pde, "eclipse.preferences.version=1\n"
                            "manifest.exportWizard=com.tibco.bw.core.design.process.editor.module.export.wizard\n")
            mod.generated.append(".settings/org.eclipse.pde.core.prefs")

        # build.properties
        bp = pdir / "build.properties"
        props = parse_build_properties(bp.read_text(encoding="utf-8", errors="replace")) if bp.exists() else []
        if not props:
            includes = [".", ".settings/", "META-INF/"]
            for d in ("Policies", "Processes", "Resources", "Schemas", "Service Descriptors",
                      ".WebResources", "lib", "Utilities"):
                if (pdir / d).is_dir():
                    includes.append(d + "/")
            props = [("bin.includes", includes)]
            changed = True
        else:
            changed = False
        if is_java:
            props_d = dict(props)
            includes = props_d.get("bin.includes", ["."])
            stale = {f"{p}/" for p in mod.java_packages} | set(mod.java_packages)
            new_includes = [v for v in includes if v not in stale]
            if (pdir / "lib").is_dir() and not any(v.rstrip("/") == "lib" for v in new_includes):
                new_includes.append("lib/")
            if "." not in new_includes:
                new_includes.insert(0, ".")
            updates = {"bin.includes": new_includes, "source..": ["src/"], "output..": ["target/classes/"]}
            if any(props_d.get(k) != v for k, v in updates.items()):
                keys = [k for k, _ in props]
                props = [(k, updates.get(k, v)) for k, v in props]
                props += [(k, v) for k, v in updates.items() if k not in keys]
                changed = True
        if changed:
            existed = bp.exists()
            write_text(bp, format_build_properties(props))
            mod.generated.append("build.properties" + (" (updated for src/)" if existed else ""))

        if is_java:
            self._ensure_java_files(mod, headers)

        if mod.generated:
            self.report.info("  generated: " + ", ".join(mod.generated))

    def _ensure_java_files(self, mod: Module, headers) -> None:
        pdir = mod.project_dir
        ee = manifest_get(headers, "Bundle-RequiredExecutionEnvironment")
        ee = ee.split(",")[0].strip() if ee else java_ee_name(mod.java_major or 52)
        if not (pdir / ".classpath").exists():
            bcp = split_clauses(manifest_get(headers, "Bundle-ClassPath") or "")
            libs = [c.split(";")[0] for c in bcp if c.lower().endswith(".jar") and (pdir / c.split(";")[0]).is_file()]
            for extra in sorted((pdir / "lib").glob("*.jar")) if (pdir / "lib").is_dir() else []:
                rel = extra.relative_to(pdir).as_posix()
                if rel not in libs:
                    libs.append(rel)
            entries = [
                f'\t<classpathentry kind="con" path="org.eclipse.jdt.launching.JRE_CONTAINER/'
                f'org.eclipse.jdt.internal.debug.ui.launcher.StandardVMType/{ee}"/>',
                '\t<classpathentry kind="con" path="org.eclipse.pde.core.requiredPlugins"/>',
                '\t<classpathentry kind="src" path="src"/>',
            ] + [f'\t<classpathentry exported="true" kind="lib" path="{xml_escape(l)}"/>' for l in libs] + [
                '\t<classpathentry kind="output" path="target/classes"/>',
            ]
            write_text(pdir / ".classpath",
                       '<?xml version="1.0" encoding="UTF-8"?>\n<classpath>\n' + "\n".join(entries) + "\n</classpath>\n")
            mod.generated.append(".classpath")
        jdt = pdir / ".settings" / "org.eclipse.jdt.core.prefs"
        if not jdt.exists():
            lvl = java_level(ee)
            write_text(jdt, "eclipse.preferences.version=1\n"
                            f"org.eclipse.jdt.core.compiler.codegen.targetPlatform={lvl}\n"
                            f"org.eclipse.jdt.core.compiler.compliance={lvl}\n"
                            f"org.eclipse.jdt.core.compiler.source={lvl}\n")
            mod.generated.append(".settings/org.eclipse.jdt.core.prefs")

    # ---- application -------------------------------------------------------------------

    def _convert_application(self, ear: zipfile.ZipFile) -> Path:
        try:
            mf_text = ear.read("META-INF/MANIFEST.MF").decode("utf-8", "replace")
        except KeyError:
            mf_text = ""
        headers = parse_manifest(mf_text)
        sym = manifest_get(headers, "Bundle-SymbolicName")
        if not sym:
            sym = Path(self.args.ear.name).stem.rsplit("_", 1)[0]
            if not sym.endswith(".application"):
                sym += ".application"
            self.report.warn(f"EAR manifest has no Bundle-SymbolicName; naming application project {sym}")
        adir = self.out / sym
        self.report.info(f"\n[application] {sym} {to_qualifier(manifest_get(headers, 'Bundle-Version') or '')}")
        generated: list[str] = []

        for info in ear.infolist():
            name = safe_member_path(info.filename)
            if name is None or info.is_dir() or not name.startswith("META-INF/"):
                continue
            if name == "META-INF/MANIFEST.MF":
                continue
            if name.startswith("META-INF/maven/"):
                if name.endswith("/pom.xml"):
                    write_text(adir / "pom.xml", ear.read(info).decode("utf-8", "replace"))
                continue
            data = ear.read(info)
            if name == "META-INF/TIBCO.xml":
                data = self._sourceify_tibco_xml(data.decode("utf-8", "replace")).encode("utf-8")
            (adir / name).parent.mkdir(parents=True, exist_ok=True)
            (adir / name).write_bytes(data)

        new_mf, _ = sourceify_manifest(mf_text) if headers else (format_manifest([
            ["Manifest-Version", "1.0"], ["Bundle-ManifestVersion", "2"],
            ["Bundle-SymbolicName", sym], ["Bundle-Version", "1.0.0.qualifier"],
            ["TIBCO-BW-Application", "META-INF/TIBCO.xml"],
            ["TIBCO-BW-ConfigProfile", "META-INF/default.substvar"]]), [])
        write_text(adir / "META-INF" / "MANIFEST.MF", new_mf)

        if not (adir / ".project").exists():
            write_text(adir / ".project", render_project(
                sym, ["com.tibco.xpd.validation.validationBuilder", "com.tibco.zion.dc.ValidationBuilder"],
                ["com.tibco.zion.dc.ApplicationNature", "com.tibco.xpd.resources.xpdNature"]))
            generated.append(".project")
        if not (adir / ".config").exists():
            write_text(adir / ".config", render_config(
                sym, [("com.tibco.bw.packageUnit.folder", "META-INF")], module=False))
            generated.append(".config")
        if generated:
            self.report.info("  generated: " + ", ".join(generated))

        # Sanity: every module named in TIBCO.xml should now be a project.
        tibco = adir / "META-INF" / "TIBCO.xml"
        if tibco.exists():
            listed = re.findall(r"<packaging:symbolicName>\s*([^<\s]+)\s*</packaging:symbolicName>",
                                tibco.read_text(encoding="utf-8", errors="replace"))
            have = {m.symbolic_name for m in self.modules}
            for s in listed:
                if s not in have:
                    self.report.warn(f"TIBCO.xml lists module {s} but the EAR has no JAR for it")
        return adir

    def _sourceify_tibco_xml(self, text: str) -> str:
        """Set each module's technologyVersion to the Bundle-Version written for that module
        (build timestamps become .qualifier; versions restored from Provide-Capability apply)."""
        by_name = {m.symbolic_name: m for m in self.modules}

        def fix(block_match: re.Match) -> str:
            block = block_match.group(0)
            sn = re.search(r"<packaging:symbolicName>\s*([^<\s]+)\s*</packaging:symbolicName>", block)
            mod = by_name.get(sn.group(1)) if sn else None

            def repl(v: re.Match) -> str:
                new = mod.source_version if mod and mod.source_version else to_qualifier(v.group(2))
                return v.group(1) + new + v.group(3)
            return re.sub(r"(<packaging:technologyVersion>\s*)([^<\s]+)(\s*</packaging:technologyVersion>)",
                          repl, block)

        return re.sub(r"<packaging:module>.*?</packaging:module>", fix, text, flags=re.S)

    def _check_module_dependencies(self) -> None:
        """Warn about module dependencies Business Studio will not be able to resolve."""
        versions = {m.symbolic_name: base_version(m.source_version) for m in self.modules}
        problems = 0
        for mod in self.modules:
            for name, wanted in required_modules(mod.headers):
                have = versions.get(name)
                if have is None:
                    self.report.warn(f"{mod.symbolic_name} requires module {name} {wanted or ''} which is not "
                                     f"in the EAR; import that project into the Studio workspace as well")
                    problems += 1
                elif wanted and base_version(wanted) != have:
                    self.report.warn(f"{mod.symbolic_name} requires {name} version {wanted}, but its "
                                     f"Bundle-Version is {have}; Studio will report a module dependency error")
                    problems += 1
        if not problems:
            self.report.info("\n[dependencies] all module dependencies resolve within the converted projects")

    # ---- Maven parent ------------------------------------------------------------------

    def _generate_parent_poms(self) -> None:
        if self.args.no_parent_pom:
            return
        projects = sorted(p for p in self.out.iterdir() if (p / "pom.xml").is_file())
        wanted: dict[Path, tuple[str, str, str]] = {}
        for p in projects:
            pom = (p / "pom.xml").read_text(encoding="utf-8", errors="replace")
            m = re.search(r"<parent>(.*?)</parent>", pom, re.S)
            if not m:
                continue
            block = m.group(1)
            g = re.search(r"<groupId>\s*([^<]+?)\s*</groupId>", block)
            a = re.search(r"<artifactId>\s*([^<]+?)\s*</artifactId>", block)
            v = re.search(r"<version>\s*([^<]+?)\s*</version>", block)
            rp = re.search(r"<relativePath>\s*([^<]*?)\s*</relativePath>", block)
            if not (g and a and v):
                continue
            rel = (rp.group(1) if rp else "..").replace("\\", "/") or ".."
            target = (p / rel).resolve()
            if target.suffix == ".xml":
                target = target.parent
            try:
                target.relative_to(self.out)
            except ValueError:
                self.report.warn(f"{p.name}: parent POM path {rel} points outside the output folder; not generated")
                continue
            if not (target / "pom.xml").exists():
                wanted[target] = (g.group(1), a.group(1), v.group(1))
        for target, (g, a, v) in wanted.items():
            modules = "".join(f"        <module>../{xml_escape(p.name)}</module>\n" for p in projects)
            pom = ('<?xml version="1.0" encoding="UTF-8"?>\n'
                   f"<!-- Reconstructed by {TOOL}: the original parent POM was not part of the EAR. "
                   "Review repositories, properties and plugin management before using in CI. -->\n"
                   '<project xmlns="http://maven.apache.org/POM/4.0.0" '
                   'xmlns:xsi="http://www.w3.org/2001/XMLSchema-instance" '
                   'xsi:schemaLocation="http://maven.apache.org/POM/4.0.0 http://maven.apache.org/xsd/maven-4.0.0.xsd">\n'
                   "    <modelVersion>4.0.0</modelVersion>\n"
                   f"    <groupId>{xml_escape(g)}</groupId>\n"
                   f"    <artifactId>{xml_escape(a)}</artifactId>\n"
                   f"    <version>{xml_escape(v)}</version>\n"
                   "    <packaging>pom</packaging>\n"
                   f"    <modules>\n{modules}    </modules>\n"
                   "</project>\n")
            write_text(target / "pom.xml", pom)
            write_text(target / ".project",
                       render_project(target.name, [M2E_BUILDER], [M2E_NATURE]))
            self.report.info(f"\n[maven parent] {target.name} (reconstructed, {len(projects)} module(s))")

    # ---- verification ------------------------------------------------------------------

    def _verify_java(self) -> None:
        javac = shutil.which(self.args.javac) or self.args.javac
        extra: list[str] = []
        for entry in self.args.classpath or []:
            for part in entry.split(os.pathsep):
                pth = Path(part)
                if pth.is_dir():
                    extra += [str(j) for j in pth.rglob("*.jar")]
                elif part:
                    extra.append(part)
        for mod in self.modules:
            src = mod.project_dir / "src"
            sources = sorted(src.rglob("*.java")) if src.is_dir() else []
            if not sources:
                continue
            libs = [str(j) for j in (mod.project_dir / "lib").glob("*.jar")] if (mod.project_dir / "lib").is_dir() else []
            lvl = java_level(java_ee_name(mod.java_major or 52))
            with tempfile.TemporaryDirectory(prefix="ear2bw-javac-") as tmp:
                argfile = Path(tmp) / "sources.txt"
                argfile.write_text("\n".join(f'"{s.as_posix()}"' for s in sources), encoding="utf-8")
                cmd = [javac, "-nowarn", "-encoding", "UTF-8", "--release", "8" if lvl == "1.8" else lvl,
                       "-d", str(Path(tmp) / "out")]
                cp = libs + extra
                if cp:
                    cmd += ["-cp", os.pathsep.join(cp)]
                cmd.append(f"@{argfile}")
                proc = subprocess.run(cmd, capture_output=True, text=True)
            if proc.returncode == 0:
                self.report.info(f"\n[verify] {mod.symbolic_name}: decompiled sources compile cleanly")
            else:
                self.report.warn(f"{mod.symbolic_name}: decompiled sources do not compile "
                                 f"(missing TIBCO/OSGi jars? pass --classpath):\n{proc.stderr.strip()}")

    # ---- report ------------------------------------------------------------------------

    def _write_report(self, ear_path: Path, app_dir: Path) -> None:
        lines = [f"{TOOL} conversion report", f"source EAR: {self.display_ear}",
                 f"output:     {self.display_out}", ""]
        lines += self.report.lines
        if self.report.warnings:
            lines += ["", "WARNINGS"] + [f"- {w}" for w in self.report.warnings]
        lines += ["", "Import: Business Studio > File > Import > General > Existing Studio Projects into "
                      "Workspace, select the output folder, tick all projects."]
        write_text(self.out / f"{TOOL}-report.txt", "\n".join(lines) + "\n")


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(
        prog=TOOL, description="Convert a TIBCO BusinessWorks 6 EAR into Business Studio projects.")
    ap.add_argument("ear", type=Path, help="path to the .ear file")
    ap.add_argument("-o", "--output", type=Path, help="output workspace folder (default: <ear name>-src)")
    ap.add_argument("--force", action="store_true", help="write into a non-empty output folder")
    ap.add_argument("--decompiler", type=Path, help="Vineflower jar (default: tools/vineflower*.jar)")
    ap.add_argument("--java", default="java", help="java executable used to run the decompiler")
    ap.add_argument("--javac", default="javac", help="javac executable used by --verify-java")
    ap.add_argument("--verify-java", action="store_true",
                    help="compile the decompiled sources to check they are valid")
    ap.add_argument("--classpath", action="append", metavar="PATH",
                    help="extra jars/dirs (dirs are searched for *.jar) for --verify-java; repeatable")
    ap.add_argument("--no-parent-pom", action="store_true",
                    help="do not reconstruct a missing Maven parent POM project")
    args = ap.parse_args(argv)
    if args.output is None:
        args.output = args.ear.with_name(args.ear.stem + "-src")
    return Converter(args).run()


if __name__ == "__main__":
    sys.exit(main())
