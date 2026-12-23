package com.aotworks.bench.web.dto;

import java.math.BigDecimal;

public record ProductDto(long id, String sku, String name, String description, String category,
                         BigDecimal price, int stock) {
}
