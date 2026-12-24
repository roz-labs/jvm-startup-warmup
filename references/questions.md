# Questions to answer before you offer an option

The questions stay the same, the answers change from release to release. Answer the ones the option touches for the versions
in front of you. `pitfalls.md` in this folder has answers that were seen on named versions; for another version they are a
hint what to ask, not the answer. What you remember is a guess until one of the sources below confirms it; a question nobody
could answer yet is told to the developer as open, with what would answer it.

| Question | Who can answer it |
|---|---|
| Does the JDK that runs the service have this feature, and is it a product, diagnostic or experimental flag? | the JVM: `lab.py doctor --flags`; the release's own documentation |
| What must be the same when something is prepared (a training run, processing in the build) and when it is used? Think of the JDK build, operating system, processor, jars and their files, JVM options, agents, garbage collector and heap. | the documentation of that release; the JVM: a run with every option of the real start command, and `lab.py doctor --cmd "<start command>" --cache <file>` for a cache that exists |
| What does the deployment add to the start command that is not in the repository? | the developer |
| What happens if something does not match: does the JVM stop, warn, or go on without it? How would someone notice that in production? | the JVM's own messages with the options of the real start command; `lab.py diagnose` counts where the classes came from |
| Is something fixed in the build that the service decides at its start today, for example by profile or property? | the framework's documentation for the project's version; the project's configuration |
| What does the preparation run execute, and what not? What does it need to get that far, and does the place where it would run have it? | the application's log of that run; the project; the developer |
| Is what was measured what is shipped: the form of the jar, the start command, the JDK? | the image definition, the session's `report.md` |
| What does it cost: memory, file size, build time, time until ready? What was not measured? | the session's `report.md`; otherwise open |
| Does a vendor's component in the process, such as an agent, support it? | the vendor's current documentation; a run with it |
