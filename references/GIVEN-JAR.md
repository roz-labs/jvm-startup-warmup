# A given jar, or a cache made elsewhere

- **Facts without starting it:** `python3 scripts/lab.py doctor --jar <jar> --java-opts="<its JAVA_OPTS>" --env`. The
  fields are explained in `DOCTOR.md` in this folder.
- **Measuring it:** a `lab-target.json` with `"jar"` instead of `"build"` makes it a target; the rest is as in
  `OWN-PROJECT.md`.
- **Can this start command use this cache?** `python3 scripts/lab.py doctor --cmd "<start command>" --cache <file>` asks
  the JVM; the application's `main` is not run.
- **Measuring with a cache made elsewhere:** mode `aot-provided` with `--cache <file>`. The JVM accepts it only if it was
  trained on the extracted layout that `lab.py` sets up.
