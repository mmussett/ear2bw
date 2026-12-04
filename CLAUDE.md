# CLAUDE.md

This file provides guidance to Claude Code (claude.ai/code) when working with code in this repository.

## What this repository is

`ear2bw.py` converts a compiled **TIBCO BusinessWorks 6 application archive (EAR)** back into projects that Business Studio can import. Java classes are decompiled to source. The repo has no build step and no automated tests. Input EARs and conversion output are git-ignored because they contain their owners' proprietary code. Keep anything client-specific (application, module or package names) out of tracked files, since the repo is public.

## ear2bw.py — EAR → Business Studio projects

`ear2bw.py` is a single Python script that uses only the standard library. It turns any BW6 EAR into a folder of projects that Business Studio can import (File > Import > Existing Studio Projects into Workspace). It decompiles Java classes with Vineflower (`tools/vineflower-*.jar`, fetched with `mvn dependency:copy -Dartifact=org.vineflower:vineflower:1.11.1 -DoutputDirectory=tools`).

```bash
python ear2bw.py path/to/<app>.ear -o out
# also compile the decompiled Java; TIBCO runtime packages (e.g. org.slf4j, com.tibco.security) must be supplied:
python ear2bw.py <ear> -o out --verify-java \
  --classpath "C:/Tibco/bw6_12/bw/6.12/system/hotfix/shared/com.tibco.tpcl.org.eclipse.jetty948_9.4.1501.014/lib/slf4j-api-2.0.16.jar" \
  --classpath "C:/Tibco/bw6_12/bw/6.12/maven/tibcrypt/com.tibco.security.tibcrypt.eclipse-2.19.400.001.jar"
```

The script refuses to write into a non-empty output folder unless you pass `--force`. Even with `--force` it never deletes anything: existing project files are treated as originals and left alone. Use a fresh folder when you test changes. It writes `ear2bw-report.txt` into the output folder.

The script changes only the following. All other files are copied byte-for-byte, and keeping it that way is a design goal:
- `MANIFEST.MF`: build-only headers (Built-By, Build-Jdk, …) are removed, `Bundle-Version x.y.z.<timestamp>` becomes `x.y.z.qualifier`, and list headers are rewritten one clause per line (the Studio style). Lines are wrapped only above 500 bytes, to stay under java.util.jar.Manifest's 512-byte line limit.
- `Bundle-Version` is restored to the design-time version from the module's own `Provide-Capability: com.tibco.bw.module; name="<sym>"; version:Version="x.y.z"`. bw6-maven-plugin stamps the pom version into `Bundle-Version` at build time, but `Require-Capability` filters in dependent modules use the `Provide-Capability` version, and Studio matches them against `Bundle-Version`. Getting this wrong causes "Module dependency error" in Studio. Modules that don't provide a capability (application modules) keep the pom version with `.qualifier`. `pom.xml` is never changed.
- `TIBCO.xml`: each module's `technologyVersion` is set to that module's final `Bundle-Version`.
- After conversion, `_check_module_dependencies` warns about any module dependency that won't resolve within the output.
- `META-INF/maven/**` is dropped. The application pom is moved from `META-INF/maven/**` to the root of the application project.
- Java: the script finds each class's package root by reading `this_class` from the constant pool, so it doesn't depend on where the class sat in the jar. Sources are decompiled into `src/`, package resources move to `src/`, and `.class` files are removed. `build.properties` gets `source.. = src/` / `output.. = target/classes/` (matching bw6-maven-plugin poms), and the script adds `.classpath` and `org.eclipse.jdt.core.prefs` if they are missing.
- Missing `.project`, `.config` (special folders, plus `Policies`/`Tests` when those folders exist), `.settings/org.eclipse.pde.core.prefs` and `build.properties` are generated. The templates come from the TIBCO sample projects shipped in `<TIBCO_HOME>/bw/<ver>/samples` (zipped Studio projects); compare against those when changing templates. A generated `.project` lists every `Require-Capability com.tibco.bw.module` and `Require-Bundle` dependency in `<projects>` (`module_dependencies`). Studio's shared-resource lookup (`SharedResourceResolver`) only searches the current project and its referenced projects. Without these references, a shared resource such as an HTTP connector in a dependency module gives "configured with non-existing shared resource" / "HttpConnector ... does not exist in the BusinessWorks Module". Existing `.project` files from the EAR are left as they are.
- If a pom's `<parent>` `relativePath` points at a project that isn't in the EAR, the script builds a minimal aggregator parent POM project.

### Docker

`Dockerfile` (base `eclipse-temurin:17-jdk-noble` plus `python3`) downloads Vineflower from Maven Central and checks it against `VINEFLOWER_SHA256`. If you bump `VINEFLOWER_VERSION`, update that hash too. `.dockerignore` is an allow-list: only `ear2bw.py`, `LICENSE` and `NOTICE` go into the build context, so EARs never end up in an image. `scripts/ear2bw-docker.{sh,ps1}` build the image if it's missing (`EAR2BW_REBUILD=1` forces a rebuild after changing `ear2bw.py`). They parse ear2bw's arguments and rewrite host paths into container paths:
- the EAR's folder is bind-mounted at `/ear`, read-write, because the default output `<ear>-src` goes next to the EAR;
- `-o` is created on the host and then mounted at `/out`;
- `--classpath`/`--decompiler` paths that exist on the host are mounted read-only at `/mnt/roN`; other values pass through unchanged, so `/tibco/...` works;
- `TIBCO_HOME` is mounted at `/tibco`, read-only.

If you add a path-taking option to `ear2bw.py`, update both wrappers' argument loops. The `.sh` wrapper handles Git Bash (`MSYS_NO_PATHCONV`, `pwd -W`, backslashes) and passes `--user` only on Linux and macOS. The wrappers also set `EAR2BW_DISPLAY_EAR` and `EAR2BW_DISPLAY_OUTPUT` to the host paths. `ear2bw.py` uses those only for the paths it prints (messages, errors, the report header); real file access always uses the container paths. The `.sh` wrapper expands arrays with `${a[@]+"${a[@]}"}` because macOS bash 3.2 treats an empty array as unbound under `set -u`. `.gitattributes` keeps `*.sh` and `Dockerfile` LF-terminated.

### Verifying a change

There is no test suite. After changing the script, convert a real EAR into a fresh folder and check that:
1. `--verify-java` reports that the decompiled sources compile (when the EAR contains Java).
2. Every file in each module JAR, except `.class` files and `META-INF/maven/**`, exists in `<out>/<Bundle-SymbolicName>/` and is byte-identical. The only expected differences are `META-INF/MANIFEST.MF`, and `build.properties` in modules that contain Java. When reading a JAR manifest, join continuation lines (`\n `) before you parse `Bundle-SymbolicName`.

## BW6 EAR anatomy

The EAR and each module inside it are plain zip files:
- EAR root: one `<Bundle-SymbolicName>_<x.y.z.timestamp>.jar` per module, plus `META-INF/` (`MANIFEST.MF`, `TIBCO.xml` listing the modules, `*.substvar` profiles, and `maven/**/pom.xml` for the application).
- Module JAR: the design-time project files (`.bwp`, `.xsd`, `.wsdl`, `.substvar`, shared resources, `META-INF/module.bwm`), so the source comes back almost unchanged. Some module JARs, typically the application module, are missing `.project`, `.config` or `build.properties`. Java modules contain compiled classes plus `lib/*.jar`.
- The module type comes from the manifest: `TIBCO-BW-ApplicationModule` means an application module, and `TIBCO-BW-SharedModule` means a shared module.

```bash
unzip -l app.ear                                   # list modules
unzip -p app.ear META-INF/TIBCO.xml                # application descriptor
unzip -p app.ear <module>.jar > m.jar && unzip -l m.jar   # look inside a module
```
