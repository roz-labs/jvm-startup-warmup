package com.aotworks.bench;

import org.junit.jupiter.api.Test;
import org.springframework.beans.factory.annotation.Autowired;
import org.springframework.boot.test.context.SpringBootTest;
import org.springframework.boot.webmvc.test.autoconfigure.AutoConfigureMockMvc;
import org.springframework.http.MediaType;
import org.springframework.test.web.servlet.MockMvc;

import static org.springframework.test.web.servlet.request.MockMvcRequestBuilders.get;
import static org.springframework.test.web.servlet.request.MockMvcRequestBuilders.post;
import static org.springframework.test.web.servlet.result.MockMvcResultMatchers.jsonPath;
import static org.springframework.test.web.servlet.result.MockMvcResultMatchers.status;

@SpringBootTest(properties = {
        "spring.datasource.url=jdbc:h2:mem:test;MODE=PostgreSQL;DATABASE_TO_LOWER=TRUE",
        "spring.datasource.username=sa", "spring.datasource.password=",
        "spring.sql.init.mode=always",
        "bench.seed.enabled=true", "bench.seed.products=50", "bench.seed.customers=10", "bench.seed.orders=20"})
@AutoConfigureMockMvc
class BenchApplicationTests {

    @Autowired
    MockMvc mvc;

    @Test
    void endpointsWork() throws Exception {
        mvc.perform(get("/api/products?page=0&size=5")).andExpect(status().isOk())
                .andExpect(jsonPath("$.content.length()").value(5));
        mvc.perform(get("/api/products/1")).andExpect(status().isOk())
                .andExpect(jsonPath("$.sku").value("SKU-000001"));
        mvc.perform(get("/api/products/search?q=lamp")).andExpect(status().isOk());
        mvc.perform(get("/api/products/999999")).andExpect(status().isNotFound());
        mvc.perform(post("/api/orders").contentType(MediaType.APPLICATION_JSON)
                        .content("{\"customerId\":1,\"lines\":[{\"productId\":2,\"quantity\":3}]}"))
                .andExpect(status().isCreated())
                .andExpect(jsonPath("$.lines[0].quantity").value(3));
        mvc.perform(post("/api/orders").contentType(MediaType.APPLICATION_JSON)
                        .content("{\"customerId\":1,\"lines\":[]}"))
                .andExpect(status().isBadRequest());
        mvc.perform(get("/api/orders/1")).andExpect(status().isOk());
        mvc.perform(get("/api/customers/1/orders")).andExpect(status().isOk());
        mvc.perform(get("/api/stats/top-products?limit=5")).andExpect(status().isOk())
                .andExpect(jsonPath("$.length()").value(5));
    }
}
