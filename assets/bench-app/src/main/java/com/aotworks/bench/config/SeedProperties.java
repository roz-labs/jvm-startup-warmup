package com.aotworks.bench.config;

import org.springframework.boot.context.properties.ConfigurationProperties;

/** Size of the data set DataSeeder loads into an empty database (template build and tests only). */
@ConfigurationProperties("bench.seed")
public record SeedProperties(
        boolean enabled,
        int categories,
        int products,
        int customers,
        int orders,
        long randomSeed) {

    public SeedProperties {
        if (categories <= 0) categories = 20;
        if (products <= 0) products = 2_000;
        if (customers <= 0) customers = 500;
        if (orders < 0) orders = 0;
    }
}
