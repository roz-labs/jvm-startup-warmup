package com.aotworks.bench.config;

import org.slf4j.Logger;
import org.slf4j.LoggerFactory;
import org.springframework.boot.context.event.ApplicationReadyEvent;
import org.springframework.context.event.EventListener;
import org.springframework.stereotype.Component;

import java.lang.management.ManagementFactory;

/**
 * Prints one machine-readable line when the app is ready. The benchmark
 * scripts parse it; it reports the JVM's own view (uptime since JVM start),
 * which excludes the time the OS needs to exec the java launcher.
 */
@Component
public class StartupReporter {

    private static final Logger log = LoggerFactory.getLogger(StartupReporter.class);

    @EventListener(ApplicationReadyEvent.class)
    public void onReady(ApplicationReadyEvent event) {
        long jvmUptimeMs = ManagementFactory.getRuntimeMXBean().getUptime();
        long springMs = event.getTimeTaken() == null ? -1 : event.getTimeTaken().toMillis();
        log.info("BENCH_READY jvmUptimeMs={} springReadyMs={} pid={}",
                jvmUptimeMs, springMs, ProcessHandle.current().pid());
    }
}
