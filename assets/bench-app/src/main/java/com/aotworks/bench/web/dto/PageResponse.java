package com.aotworks.bench.web.dto;

import java.util.List;

/** One page of results plus the total count (LIMIT/OFFSET paging). */
public record PageResponse<T>(List<T> content, int page, int size, long totalElements) {
}
