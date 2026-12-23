package com.aotworks.bench.web.dto;

import java.math.BigDecimal;
import java.time.Instant;
import java.util.List;

public record OrderDto(long id, long customerId, String customerEmail, String status, Instant createdAt,
                       BigDecimal total, List<Line> lines) {

    public record Line(long productId, String productName, int quantity, BigDecimal unitPrice) {
    }
}
