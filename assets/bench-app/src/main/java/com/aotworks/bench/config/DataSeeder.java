package com.aotworks.bench.config;

import com.aotworks.bench.order.OrderService;
import com.aotworks.bench.web.dto.CreateOrderRequest;
import org.slf4j.Logger;
import org.slf4j.LoggerFactory;
import org.springframework.beans.factory.SmartInitializingSingleton;
import org.springframework.jdbc.core.JdbcTemplate;
import org.springframework.stereotype.Component;
import org.springframework.transaction.support.TransactionTemplate;

import java.time.OffsetDateTime;
import java.time.ZoneOffset;
import java.util.ArrayList;
import java.util.List;
import java.util.Random;

/**
 * Loads a deterministic data set into an empty database. It is NOT part of a normal
 * startup (bench.seed.enabled=false by default): lab.py runs it once to build the
 * Postgres template database, and every measured run starts from a copy of that
 * template, like a real service starting against a database that already has data.
 */
@Component
public class DataSeeder implements SmartInitializingSingleton {

    private static final Logger log = LoggerFactory.getLogger(DataSeeder.class);
    private static final String[] ADJECTIVES = {"Compact", "Smart", "Rugged", "Eco", "Pro", "Classic", "Ultra", "Mini"};
    private static final String[] NOUNS = {"Lamp", "Kettle", "Backpack", "Monitor", "Chair", "Headset", "Bottle", "Drill"};
    private static final String[] CITIES = {"Istanbul", "Ankara", "Izmir", "Berlin", "Amsterdam", "Lisbon", "Austin", "Osaka"};

    private final SeedProperties props;
    private final JdbcTemplate jdbc;
    private final OrderService orders;
    private final TransactionTemplate tx;

    public DataSeeder(SeedProperties props, JdbcTemplate jdbc, OrderService orders, TransactionTemplate tx) {
        this.props = props;
        this.jdbc = jdbc;
        this.orders = orders;
        this.tx = tx;
    }

    @Override
    public void afterSingletonsInstantiated() {
        if (!props.enabled()) {
            return;
        }
        Long existing = jdbc.queryForObject("select count(*) from product", Long.class);
        if (existing != null && existing > 0) {
            log.info("Seed skipped: database already has {} products", existing);
            return;
        }
        long start = System.nanoTime();
        Random rnd = new Random(props.randomSeed());
        OffsetDateTime now = OffsetDateTime.now(ZoneOffset.UTC);

        tx.executeWithoutResult(s -> {
            List<Object[]> cats = new ArrayList<>();
            for (int i = 1; i <= props.categories(); i++) {
                cats.add(new Object[]{"category-" + i, "Category " + i});
            }
            // fresh identity columns: rows get ids 1..n in insertion order, which the references below rely on
            jdbc.batchUpdate("insert into category (slug, name) values (?, ?)", cats);

            List<Object[]> products = new ArrayList<>();
            for (int i = 1; i <= props.products(); i++) {
                String name = ADJECTIVES[rnd.nextInt(ADJECTIVES.length)] + " " + NOUNS[rnd.nextInt(NOUNS.length)] + " " + i;
                products.add(new Object[]{"SKU-%06d".formatted(i), name,
                        "Description for " + name + ". " + "Lorem ipsum dolor sit amet. ".repeat(1 + rnd.nextInt(4)),
                        1L + rnd.nextInt(props.categories()), 500L + rnd.nextInt(200_000), 1_000_000});
            }
            jdbc.batchUpdate("""
                    insert into product (sku, name, description, category_id, price_cents, stock)
                    values (?, ?, ?, ?, ?, ?)""", products);

            List<Object[]> customers = new ArrayList<>();
            for (int i = 1; i <= props.customers(); i++) {
                customers.add(new Object[]{"customer" + i + "@example.com", "Customer " + i,
                        CITIES[rnd.nextInt(CITIES.length)], now});
            }
            jdbc.batchUpdate("""
                    insert into customer (email, full_name, city, created_at)
                    values (?, ?, ?, ?)""", customers);
        });

        for (int i = 0; i < props.orders(); i++) {
            int lineCount = 1 + rnd.nextInt(4);
            List<CreateOrderRequest.Line> lines = new ArrayList<>(lineCount);
            for (int l = 0; l < lineCount; l++) {
                lines.add(new CreateOrderRequest.Line(1L + rnd.nextInt(props.products()), 1 + rnd.nextInt(3)));
            }
            orders.create(new CreateOrderRequest(1L + rnd.nextInt(props.customers()), lines));
        }

        log.info("Seeded {} categories, {} products, {} customers, {} orders in {} ms",
                props.categories(), props.products(), props.customers(), props.orders(),
                (System.nanoTime() - start) / 1_000_000);
    }
}
