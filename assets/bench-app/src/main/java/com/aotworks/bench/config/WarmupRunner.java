package com.aotworks.bench.config;

import org.slf4j.Logger;
import org.slf4j.LoggerFactory;
import org.springframework.boot.ApplicationArguments;
import org.springframework.boot.ApplicationRunner;
import org.springframework.core.env.Environment;
import org.springframework.stereotype.Component;

import java.net.URI;
import java.net.http.HttpClient;
import java.net.http.HttpRequest;
import java.net.http.HttpResponse;
import java.time.Duration;
import java.util.concurrent.ExecutorService;
import java.util.concurrent.Executors;
import java.util.concurrent.atomic.AtomicInteger;

/**
 * Optional self-warmup before the app reports ready.
 *
 * Runners run after the web server has started but before ApplicationReadyEvent,
 * so the readiness probe stays DOWN while these requests go through the full
 * HTTP stack (Tomcat, MVC, Jackson, JPA). Read-only GETs only: a warmup must not
 * change business data.
 *
 * The bean is always registered and the switch is read at run time, so the same
 * Spring AOT build works with warmup on and off.
 *
 *   --bench.warmup.requests=300   total requests (0 = off, default)
 *   --bench.warmup.concurrency=8  parallel callers
 */
@Component
public class WarmupRunner implements ApplicationRunner {

    private static final Logger log = LoggerFactory.getLogger(WarmupRunner.class);

    private static final String[] PATHS = {
            "/api/products/%d",
            "/api/products?page=0&size=20",
            "/api/products?page=1&size=20&category=category-3",
            "/api/products/search?q=lamp&size=10",
            "/api/orders/%d",
            "/api/customers/%d/orders",
            "/api/stats/top-products?limit=10",
    };

    private final Environment env;

    public WarmupRunner(Environment env) {
        this.env = env;
    }

    @Override
    public void run(ApplicationArguments args) throws Exception {
        int total = env.getProperty("bench.warmup.requests", Integer.class, 0);
        if (total <= 0) {
            return;
        }
        int concurrency = env.getProperty("bench.warmup.concurrency", Integer.class, 8);
        String port = env.getProperty("local.server.port");
        String base = "http://127.0.0.1:" + port;
        HttpClient client = HttpClient.newBuilder()
                .version(HttpClient.Version.HTTP_1_1)
                .connectTimeout(Duration.ofSeconds(5))
                .build();

        long t0 = System.nanoTime();
        AtomicInteger next = new AtomicInteger();
        AtomicInteger errors = new AtomicInteger();
        try (ExecutorService ex = Executors.newFixedThreadPool(concurrency)) {
            for (int w = 0; w < concurrency; w++) {
                ex.submit(() -> {
                    int i;
                    while ((i = next.getAndIncrement()) < total) {
                        String path = PATHS[i % PATHS.length].formatted(1 + (i * 7) % 400);
                        try {
                            HttpResponse<Void> r = client.send(
                                    HttpRequest.newBuilder(URI.create(base + path)).timeout(Duration.ofSeconds(10)).GET().build(),
                                    HttpResponse.BodyHandlers.discarding());
                            if (r.statusCode() >= 400) errors.incrementAndGet();
                        } catch (Exception e) {
                            errors.incrementAndGet();
                        }
                    }
                });
            }
        }
        log.info("BENCH_WARMUP requests={} concurrency={} errors={} tookMs={}",
                total, concurrency, errors.get(), (System.nanoTime() - t0) / 1_000_000);
    }
}
