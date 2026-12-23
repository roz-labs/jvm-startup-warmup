package com.aotworks.bench.web.dto;

import java.math.BigDecimal;
import java.time.Instant;

public record OrderSummaryDto(long id, String status, Instant createdAt, BigDecimal total) {
}
