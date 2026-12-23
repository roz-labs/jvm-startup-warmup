package com.aotworks.bench;

import org.springframework.boot.SpringApplication;
import org.springframework.boot.autoconfigure.SpringBootApplication;
import org.springframework.boot.context.metrics.buffering.BufferingApplicationStartup;
import org.springframework.boot.context.properties.ConfigurationPropertiesScan;
import org.springframework.cache.annotation.EnableCaching;

@SpringBootApplication
@EnableCaching
@ConfigurationPropertiesScan
public class BenchApplication {

    public static void main(String[] args) {
        SpringApplication app = new SpringApplication(BenchApplication.class);
        // Opt-in: -Dbench.startup-trace=true records every startup step (bean creation,
        // config processing, ...) with its duration; read it at GET /actuator/startup.
        // Off by default because recording costs a little startup time itself.
        if (Boolean.getBoolean("bench.startup-trace")) {
            app.setApplicationStartup(new BufferingApplicationStartup(20_000));
        }
        app.run(args);
    }
}
