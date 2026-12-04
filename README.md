# ear2bw

Convert a compiled **TIBCO BusinessWorks 6 application archive (`.ear`)** back into source projects that you can import into **TIBCO Business Studio**. The tool decompiles any Java classes in the EAR to `.java` source.

Use it when the deployed EAR is all you have left: lost source, a repository that no longer matches production, or an inherited application.

## What it does

A BW6 EAR is a zip that holds one OSGi bundle (`.jar`) per module and an application descriptor (`META-INF/TIBCO.xml`). The module JARs still contain most of the design-time files (`.bwp` processes, schemas, WSDLs, shared resources, substitution variables), but the build has changed or removed what Studio needs. `ear2bw` reverses that:

| In the EAR | In the output |
|---|---|
| `<Module>_x.y.z.<timestamp>.jar` | Project folder `<Bundle-SymbolicName>/` |
| Compiled `.class` files | Decompiled `.java` files in `src/`, with `.classpath` and Java project settings |
| `Bundle-Version: 2.0.16.202508250847` | `Bundle-Version: 2.0.16.qualifier` |
| Build-only manifest headers (`Built-By`, `Build-Jdk`, `Archiver-Version`, …) | Removed |
| `META-INF/maven/**` | Removed (each project keeps its `pom.xml` at its root) |
| Missing `.project`, `.config`, `build.properties`, `.settings/` | Generated from the standard Studio templates |
| EAR `META-INF/` (`TIBCO.xml`, `*.substvar`, pom) | `<app>.application/` project, with module versions in `TIBCO.xml` reset to `.qualifier` |
| `<parent>` POM referenced but not in the EAR | A minimal parent POM project that lists every module, so the Maven build resolves |

Every other file is copied **byte for byte**. Processes, schemas, WSDLs, resources and substvars are not rewritten.

### Java decompilation

If a module contains `.class` files (custom Java used by the Java palette, for example), `ear2bw`:

1. Finds each class's real package by reading the class file itself, so it works wherever the class sat in the JAR.
2. Decompiles all classes with [Vineflower](https://github.com/Vineflower/vineflower). The module's `lib/*.jar` files go on the decompiler's classpath so types resolve properly.
3. Writes the sources to `src/` and moves any non-class resources from the package folders there too.
4. Removes the `.class` files and sets `source.. = src/` / `output.. = target/classes/` in `build.properties`, matching the bw6-maven-plugin convention.
5. Adds the Java nature to `.project` and creates `.classpath` (JRE level taken from the bundle's `Bundle-RequiredExecutionEnvironment` or the class-file version). The `.classpath` also lists every jar in `lib/`.

If a method can't be decompiled cleanly, the report says which file it's in. Vineflower marks such methods with a `$VF:` comment.

## Requirements

- **Python 3.9+**, standard library only.
- **Java 17+** to run the decompiler (Vineflower 1.10 and later need it). A JDK is needed if you use `--verify-java`.
- **Vineflower jar.** The tool looks for `tools/vineflower*.jar` next to `ear2bw.py`. To fetch it:

  ```bash
  mvn dependency:copy -Dartifact=org.vineflower:vineflower:1.11.1 -DoutputDirectory=tools
  ```

  You can also download it yourself and pass `--decompiler path/to/vineflower.jar`.

Without a decompiler the conversion still runs. The `.class` files are put in an `ear2bw-classes/` folder in the module and a warning is reported.

## Usage

```bash
python ear2bw.py path/to/MyApp.application_1.0.0.ear -o out
```

Then, in Business Studio:

1. **File > Import > General > Existing Studio Projects into Workspace**
2. Set the root directory to the output folder (`out`).
3. Select all projects and click **Finish**.

If the EAR was built with an older BW version than your Studio, Studio may offer to upgrade the projects on import. That is expected.

### Options

| Option | Description |
|---|---|
| `ear` | Path to the `.ear` file (required). |
| `-o, --output DIR` | Output folder. Default: `<ear name>-src` next to the EAR. |
| `--force` | Write into a non-empty output folder. Files already there are kept, not regenerated, so a fresh folder is recommended. |
| `--decompiler JAR` | Vineflower jar to use (default: `tools/vineflower*.jar`). |
| `--java EXE` | `java` executable used to run the decompiler (default: `java` on `PATH`). |
| `--verify-java` | After decompiling, compile the generated sources with `javac` to check they are valid. |
| `--javac EXE` | `javac` executable for `--verify-java` (default: `javac` on `PATH`). |
| `--classpath PATH` | Extra jars or folders for `--verify-java`. Folders are searched for `*.jar`. Repeatable; also accepts OS-path-separated lists. |
| `--no-parent-pom` | Don't create a missing Maven parent POM project. |

### Checking the decompiled Java

Custom Java in BW often imports packages that the BW runtime provides (for example `org.slf4j` or `com.tibco.security`). Those packages aren't in the EAR, so supply them from your TIBCO installation when you use `--verify-java`:

```bash
python ear2bw.py MyApp.ear -o out --verify-java \
  --classpath "C:/Tibco/bw6_12/bw/6.12/system/hotfix/shared/com.tibco.tpcl.org.eclipse.jetty948_9.4.1501.014/lib/slf4j-api-2.0.16.jar" \
  --classpath "C:/Tibco/bw6_12/bw/6.12/maven/tibcrypt/com.tibco.security.tibcrypt.eclipse-2.19.400.001.jar"
```

These paths are examples from a BW 6.12 install; adjust them for yours. Studio doesn't need this because it resolves these packages itself through the module's `Import-Package` header.

## Output

For an EAR containing one application module and several shared modules:

```
out/
├── MyApp.application/            # application project: META-INF/TIBCO.xml, *.substvar, pom.xml
├── MyApp.module/                 # application module: Processes/, Schemas/, Resources/, ...
├── LIB_SHARED-implement.module/  # shared module
│   ├── src/com/example/...java   # decompiled Java (only if the module had classes)
│   ├── lib/*.jar                 # third-party jars, unchanged
│   └── .classpath
├── MyApp.parent/                 # only if a pom referenced a missing parent
└── ear2bw-report.txt             # what was converted, generated and any warnings
```

The tool prints a summary as it runs and writes the same summary, plus any warnings, to `ear2bw-report.txt`.

## Limitations

- **Decompiled Java is not the original source.** Comments, local variable names (unless the class was compiled with debug info) and formatting are lost. Some constructs come back as equivalent but different code. Review it before you change it.
- **Generated project files are reconstructed.** `.project`, `.config`, `.classpath` and the parent POM use standard Studio templates, not the originals. The reconstructed parent POM won't have any repositories, properties or plugin management the original may have had. Review it before you use it in a CI build.
- **Only what's in the EAR can be recovered.** Design-time-only content that the build leaves out (for example unit tests or project documentation) is gone.
- **The tool doesn't check BW versions.** The projects keep the `TIBCO-BW-Version` they were built with; Studio handles any upgrade.

## License

`ear2bw` is licensed under the [Apache License, Version 2.0](LICENSE). See [NOTICE](NOTICE) for the copyright notice.

Vineflower is a separate project, also under Apache-2.0, and is not part of this repository's license. The EARs you convert, and the code recovered from them, belong to their owners. Running this tool doesn't change who owns them or how they're licensed.
