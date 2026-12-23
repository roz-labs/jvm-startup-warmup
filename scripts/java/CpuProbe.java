/**
 * Prints Runtime.availableProcessors(): how many CPUs a JVM started this way believes it has
 * (affinity, cgroup quota and -XX:ActiveProcessorCount all show up here). Run as a source file:
 *   java [options] scripts/java/CpuProbe.java
 */
public class CpuProbe {
    public static void main(String[] args) {
        System.out.println(Runtime.getRuntime().availableProcessors());
    }
}
