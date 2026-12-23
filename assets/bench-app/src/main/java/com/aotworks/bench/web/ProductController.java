package com.aotworks.bench.web;

import com.aotworks.bench.catalog.CatalogService;
import com.aotworks.bench.web.dto.ProductDto;
import com.aotworks.bench.web.dto.PageResponse;
import org.springframework.web.bind.annotation.GetMapping;
import org.springframework.web.bind.annotation.PathVariable;
import org.springframework.web.bind.annotation.RequestMapping;
import org.springframework.web.bind.annotation.RequestParam;
import org.springframework.web.bind.annotation.RestController;

@RestController
@RequestMapping("/api/products")
public class ProductController {

    private final CatalogService catalog;

    public ProductController(CatalogService catalog) {
        this.catalog = catalog;
    }

    @GetMapping
    public PageResponse<ProductDto> list(@RequestParam(required = false) String category,
                                         @RequestParam(defaultValue = "0") int page,
                                         @RequestParam(defaultValue = "20") int size) {
        return catalog.list(category, Math.max(page, 0), OrderController.clamp(size));
    }

    @GetMapping("/search")
    public PageResponse<ProductDto> search(@RequestParam String q,
                                           @RequestParam(defaultValue = "0") int page,
                                           @RequestParam(defaultValue = "20") int size) {
        return catalog.search(q, Math.max(page, 0), OrderController.clamp(size));
    }

    @GetMapping("/{id}")
    public ProductDto get(@PathVariable long id) {
        return catalog.get(id);
    }
}
