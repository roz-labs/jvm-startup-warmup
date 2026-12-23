import java.io.IOException;
import java.io.PrintWriter;
import java.net.URI;
import java.net.http.HttpClient;
import java.net.http.HttpRequest;
import java.net.http.HttpResponse;
import java.nio.charset.StandardCharsets;
import java.nio.file.Files;
import java.nio.file.Path;
import java.time.Duration;
import java.util.ArrayList;
import java.util.Arrays;
import java.util.HashMap;
import java.util.List;
import java.util.Locale;
import java.util.Map;
import java.util.concurrent.ConcurrentSkipListMap;
import java.util.concurrent.ExecutorService;
import java.util.concurrent.Executors;
import java.util.concurrent.Semaphore;
import java.util.concurrent.ThreadLocalRandom;
import java.util.concurrent.TimeUnit;
import java.util.concurrent.atomic.AtomicLong;
import java.util.concurrent.locks.LockSupport;
import java.util.regex.Matcher;
import java.util.regex.Pattern;
import java.util.stream.Collectors;

/**
 * Dependency-free HTTP load generator for the bench app (JDK 21+).
 *
 * Open-loop by default: requests are scheduled at a fixed rate and latency is
 * measured from the *intended* send time, so a stalled JVM (JIT, GC, class
 * loading) shows up in the percentiles instead of silently lowering the load
 * (no coordinated omission). With --rate 0 it runs closed-loop with
 * --concurrency workers instead.
 *
 * Output: one CSV row per time bucket: bucket_start_s,requests,errors,p50_ms,p90_ms,p99_ms,max_ms
 * and a one-line JSON summary on stdout.
 */
public class LoadGen {

    static final String[] SEARCH_TERMS = {"lamp", "kettle", "backpack", "monitor", "chair", "headset", "bottle", "drill", "pro", "eco"};

    final String base;
    final int products, customers, orders, categories;
    final HttpClient client;
    final long t0;
    final long bucketNanos;
    final Map<Integer, Bucket> buckets = new HashMap<>();
    final AtomicLong inFlightPeak = new AtomicLong();
    /** Every request by its answer: "HTTP 200", "HTTP 401", "no answer". A redirect is not followed. */
    final Map<String, Long> answers = new ConcurrentSkipListMap<>();
    /** From --requests: a target's own request list (lab.py writes it); null = the bench app's built-in mix. */
    final List<HttpRequest> reqs;
    final long[] cumWeight;

    record Req(String method, String path, String contentType, byte[] body, String headers) {}

    static final Pattern ENV_REF = Pattern.compile("\\$\\{([A-Za-z_][A-Za-z0-9_]*)\\}");

    /**
     * One request per line, tab separated: weight, method, path, content type ('-' = none), body in base64 ('-' = none),
     * and optionally headers in base64 ("Name: value" lines; ${NAME} in a value = that environment variable).
     */
    static List<Object[]> readRequests(String file) throws IOException {
        List<Object[]> out = new ArrayList<>();
        for (String line : Files.readAllLines(Path.of(file))) {
            if (line.isBlank() || line.startsWith("#")) continue;
            String[] f = line.split("\t", -1);
            if (f.length != 5 && f.length != 6)
                throw new IllegalArgumentException("--requests: 5 or 6 tab separated fields expected: " + line);
            byte[] body = f[4].equals("-") ? null : java.util.Base64.getDecoder().decode(f[4]);
            out.add(new Object[]{Long.parseLong(f[0]), new Req(f[1], f[2], f[3].equals("-") ? null : f[3], body,
                    f.length == 6 ? new String(java.util.Base64.getDecoder().decode(f[5]), StandardCharsets.UTF_8) : "")});
        }
        if (out.isEmpty()) throw new IllegalArgumentException("--requests: no requests in " + file);
        return out;
    }

    static HttpRequest build(String base, Req q) {
        HttpRequest.Builder b = HttpRequest.newBuilder(URI.create(base + q.path())).timeout(Duration.ofSeconds(10));
        if (q.contentType() != null) b.header("Content-Type", q.contentType());
        for (String h : q.headers().lines().toList()) {
            int colon = h.indexOf(':');
            String value = ENV_REF.matcher(h.substring(colon + 1).strip()).replaceAll(m -> {
                String v = System.getenv(m.group(1));
                if (v == null) throw new IllegalArgumentException("environment variable " + m.group(1) + " is not set");
                return Matcher.quoteReplacement(v);
            });
            b.header(h.substring(0, colon), value);
        }
        return b.method(q.method(), q.body() == null ? HttpRequest.BodyPublishers.noBody()
                : HttpRequest.BodyPublishers.ofByteArray(q.body())).build();
    }

    static final class Bucket {
        long[] lat = new long[256];
        int n;
        int errors;

        synchronized void add(long nanos, boolean ok) {
            if (!ok) errors++;
            if (n == lat.length) lat = Arrays.copyOf(lat, n * 2);
            lat[n++] = nanos;
        }
    }

    static HttpClient newClient() {
        return HttpClient.newBuilder()
                .version(HttpClient.Version.HTTP_1_1)
                .connectTimeout(Duration.ofSeconds(5))
                .executor(Executors.newVirtualThreadPerTaskExecutor())
                .build();
    }

    LoadGen(Map<String, String> a) {
        this(a, a.getOrDefault("url", "http://localhost:8080"), newClient());
    }

    LoadGen(Map<String, String> a, String url, HttpClient client) {
        base = url.replaceAll("/$", "");
        products = Integer.parseInt(a.getOrDefault("products", "2000"));
        customers = Integer.parseInt(a.getOrDefault("customers", "500"));
        orders = Integer.parseInt(a.getOrDefault("orders", "500"));
        categories = Integer.parseInt(a.getOrDefault("categories", "20"));
        bucketNanos = TimeUnit.MILLISECONDS.toNanos(Long.parseLong(a.getOrDefault("bucket-ms", "1000")));
        if (a.containsKey("requests")) {
            try {
                List<Object[]> rs = readRequests(a.get("requests"));
                reqs = new ArrayList<>();
                cumWeight = new long[rs.size()];
                long sum = 0;
                for (int i = 0; i < rs.size(); i++) {
                    sum += (Long) rs.get(i)[0];
                    cumWeight[i] = sum;
                    reqs.add(build(base, (Req) rs.get(i)[1]));  // a request that cannot be sent stops the load here
                }
            } catch (IOException e) {
                throw new java.io.UncheckedIOException(e);
            }
        } else {
            reqs = null;
            cumWeight = null;
        }
        this.client = client;
        t0 = System.nanoTime();
    }

    /** Weighted request mix that touches web, validation, JPA reads/writes, caching and aggregation. */
    HttpRequest nextRequest() {
        ThreadLocalRandom r = ThreadLocalRandom.current();
        if (reqs != null) {
            long x = r.nextLong(cumWeight[cumWeight.length - 1]);
            int i = 0;
            while (cumWeight[i] <= x) i++;
            return reqs.get(i);
        }
        int p = r.nextInt(100);
        String path;
        if (p < 35) {
            path = "/api/products/" + (1 + r.nextInt(products));
        } else if (p < 60) {
            path = "/api/products?page=" + r.nextInt(5) + "&size=20"
                    + (r.nextBoolean() ? "&category=category-" + (1 + r.nextInt(categories)) : "");
        } else if (p < 75) {
            path = "/api/products/search?q=" + SEARCH_TERMS[r.nextInt(SEARCH_TERMS.length)] + "&size=10";
        } else if (p < 85) {
            int lines = 1 + r.nextInt(3);
            StringBuilder body = new StringBuilder("{\"customerId\":").append(1 + r.nextInt(customers)).append(",\"lines\":[");
            for (int i = 0; i < lines; i++) {
                if (i > 0) body.append(',');
                body.append("{\"productId\":").append(1 + r.nextInt(products)).append(",\"quantity\":").append(1 + r.nextInt(3)).append('}');
            }
            body.append("]}");
            return HttpRequest.newBuilder(URI.create(base + "/api/orders"))
                    .timeout(Duration.ofSeconds(10))
                    .header("Content-Type", "application/json")
                    .POST(HttpRequest.BodyPublishers.ofString(body.toString()))
                    .build();
        } else if (p < 92) {
            path = "/api/orders/" + (1 + r.nextInt(Math.max(1, orders)));
        } else if (p < 97) {
            path = "/api/customers/" + (1 + r.nextInt(customers)) + "/orders";
        } else {
            path = "/api/stats/top-products?limit=10";
        }
        return HttpRequest.newBuilder(URI.create(base + path)).timeout(Duration.ofSeconds(10)).GET().build();
    }

    void execute(long intendedStart) {
        boolean ok;
        String answer = "no answer";
        try {
            HttpResponse<byte[]> resp = client.send(nextRequest(), HttpResponse.BodyHandlers.ofByteArray());
            // 409 (stock / optimistic lock) is a legitimate business answer, not a failure of the server.
            ok = resp.statusCode() < 400 || resp.statusCode() == 409;
            answer = "HTTP " + resp.statusCode();
        } catch (IOException e) {
            ok = false;
        } catch (InterruptedException e) {
            Thread.currentThread().interrupt();
            return;
        }
        long end = System.nanoTime();
        answers.merge(answer, 1L, Long::sum);
        int idx = (int) ((intendedStart - t0) / bucketNanos);
        Bucket b;
        synchronized (buckets) {
            b = buckets.computeIfAbsent(idx, k -> new Bucket());
        }
        b.add(end - intendedStart, ok);
    }

    void runOpenLoop(double rate, long durationNanos, int maxInFlight) throws InterruptedException {
        long period = (long) (1_000_000_000L / rate);
        Semaphore permits = new Semaphore(maxInFlight);
        AtomicLong inFlight = new AtomicLong();
        try (ExecutorService ex = Executors.newVirtualThreadPerTaskExecutor()) {
            for (long i = 0; ; i++) {
                long intended = t0 + i * period;
                if (intended - t0 >= durationNanos) break;
                long wait = intended - System.nanoTime();
                if (wait > 0) LockSupport.parkNanos(wait);
                // If too many requests are stuck we wait here; the delay is still charged
                // to the request because latency is measured from `intended`.
                permits.acquire();
                inFlightPeak.accumulateAndGet(inFlight.incrementAndGet(), Math::max);
                ex.submit(() -> {
                    try {
                        execute(intended);
                    } finally {
                        inFlight.decrementAndGet();
                        permits.release();
                    }
                });
            }
        }
    }

    void runClosedLoop(int concurrency, long durationNanos) throws InterruptedException {
        try (ExecutorService ex = Executors.newVirtualThreadPerTaskExecutor()) {
            for (int w = 0; w < concurrency; w++) {
                ex.submit(() -> {
                    long start;
                    while ((start = System.nanoTime()) - t0 < durationNanos) {
                        execute(start);
                    }
                });
            }
        }
    }

    static double pct(long[] sorted, int n, double q) {
        if (n == 0) return Double.NaN;
        int rank = (int) Math.ceil(q * n) - 1;
        return sorted[Math.max(0, Math.min(n - 1, rank))] / 1e6;
    }

    void write(Path out) throws IOException {
        List<Integer> keys;
        synchronized (buckets) {
            keys = new ArrayList<>(buckets.keySet());
        }
        keys.sort(null);
        long total = 0, errors = 0;
        long[] all = new long[0];
        int allN = 0;
        double bucketS = bucketNanos / 1e9;
        try (PrintWriter w = new PrintWriter(Files.newBufferedWriter(out))) {
            w.println("bucket_start_s,requests,errors,p50_ms,p90_ms,p99_ms,max_ms");
            for (int k : keys) {
                Bucket b = buckets.get(k);
                long[] s = Arrays.copyOf(b.lat, b.n);
                Arrays.sort(s);
                w.printf(Locale.ROOT, "%.3f,%d,%d,%.3f,%.3f,%.3f,%.3f%n", k * bucketS, b.n, b.errors,
                        pct(s, b.n, .50), pct(s, b.n, .90), pct(s, b.n, .99), pct(s, b.n, 1.0));
                total += b.n;
                errors += b.errors;
                all = Arrays.copyOf(all, allN + s.length);
                System.arraycopy(s, 0, all, allN, s.length);
                allN += s.length;
            }
        }
        Arrays.sort(all, 0, allN);
        System.out.printf(Locale.ROOT,
                "{\"requests\":%d,\"errors\":%d,\"p50_ms\":%.3f,\"p90_ms\":%.3f,\"p99_ms\":%.3f,\"max_ms\":%.3f,\"peak_in_flight\":%d,\"answers\":{%s}}%n",
                total, errors, pct(all, allN, .50), pct(all, allN, .90), pct(all, allN, .99), pct(all, allN, 1.0),
                inFlightPeak.get(), answers.entrySet().stream().map(e -> "\"" + e.getKey() + "\":" + e.getValue())
                        .collect(Collectors.joining(",")));
    }

    static Map<String, String> parse(String[] args) {
        Map<String, String> m = new HashMap<>();
        for (int i = 0; i < args.length; i++) {
            if (!args[i].startsWith("--")) throw new IllegalArgumentException("unexpected arg " + args[i]);
            String k = args[i].substring(2);
            int eq = k.indexOf('=');
            if (eq >= 0) m.put(k.substring(0, eq), k.substring(eq + 1));
            else m.put(k, args[++i]);
        }
        return m;
    }

    public static void main(String[] args) throws Exception {
        Map<String, String> a = parse(args);
        if (a.containsKey("help")) {
            System.out.println("""
                    usage: java LoadGen.java [--url http://localhost:8080] [--duration-s 60] [--rate 200]
                                             [--concurrency 16] [--max-in-flight 512] [--bucket-ms 1000]
                                             [--out warmup.csv] [--products 2000] [--customers 500] [--orders 500]
                                             [--requests requests.tsv]
                      --requests  the target's own requests instead of the bench app's mix; one per line, tab
                                  separated: weight, method, path, content type or '-', base64 body or '-',
                                  optionally base64 headers ("Name: value" lines, ${NAME} from the environment).
                      --rate > 0  open-loop at fixed requests/second (default, latency from intended send time)
                      --rate 0    closed-loop with --concurrency workers
                      --client-warmup-url URL [--client-warmup-s 20]
                                  first warm this client (JIT, HttpClient) against another, already warm
                                  instance, print CLIENT_WARM, wait for a line on stdin, then measure --url.
                                  Removes the load generator's own cold start from the first seconds.""");
            return;
        }
        long duration = TimeUnit.SECONDS.toNanos(Long.parseLong(a.getOrDefault("duration-s", "60")));
        double rate = Double.parseDouble(a.getOrDefault("rate", "200"));
        LoadGen g;
        if (a.containsKey("client-warmup-url")) {
            HttpClient client = newClient();
            LoadGen warm = new LoadGen(a, a.get("client-warmup-url"), client);
            long warmNanos = TimeUnit.SECONDS.toNanos(Long.parseLong(a.getOrDefault("client-warmup-s", "20")));
            if (rate > 0) warm.runOpenLoop(rate, warmNanos, Integer.parseInt(a.getOrDefault("max-in-flight", "512")));
            else warm.runClosedLoop(Integer.parseInt(a.getOrDefault("concurrency", "16")), warmNanos);
            System.out.println("CLIENT_WARM");
            System.out.flush();
            new java.io.BufferedReader(new java.io.InputStreamReader(System.in)).readLine();
            g = new LoadGen(a, a.getOrDefault("url", "http://localhost:8080"), client);
        } else {
            g = new LoadGen(a);
        }
        if (rate > 0) {
            g.runOpenLoop(rate, duration, Integer.parseInt(a.getOrDefault("max-in-flight", "512")));
        } else {
            g.runClosedLoop(Integer.parseInt(a.getOrDefault("concurrency", "16")), duration);
        }
        g.write(Path.of(a.getOrDefault("out", "warmup.csv")));
    }
}
