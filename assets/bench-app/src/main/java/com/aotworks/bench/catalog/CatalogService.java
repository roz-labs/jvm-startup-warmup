package com.aotworks.bench.catalog;

import com.aotworks.bench.web.NotFoundException;
import com.aotworks.bench.web.dto.PageResponse;
import com.aotworks.bench.web.dto.ProductDto;
import org.springframework.cache.annotation.Cacheable;
import org.springframework.stereotype.Service;

@Service
public class CatalogService {

    private final ProductRepository products;

    public CatalogService(ProductRepository products) {
        this.products = products;
    }

    public PageResponse<ProductDto> list(String category, int page, int size) {
        return (category == null || category.isBlank())
                ? products.page(page, size)
                : products.pageInCategory(category, page, size);
    }

    public PageResponse<ProductDto> search(String q, int page, int size) {
        return products.search(q, page, size);
    }

    @Cacheable("products")
    public ProductDto get(long id) {
        return products.find(id).orElseThrow(() -> new NotFoundException("product " + id));
    }
}
