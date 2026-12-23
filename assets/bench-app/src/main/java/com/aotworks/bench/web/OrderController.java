package com.aotworks.bench.web;

import com.aotworks.bench.order.OrderService;
import com.aotworks.bench.web.dto.CreateOrderRequest;
import com.aotworks.bench.web.dto.OrderDto;
import com.aotworks.bench.web.dto.OrderSummaryDto;
import com.aotworks.bench.web.dto.PageResponse;
import com.aotworks.bench.web.dto.TopProductDto;
import jakarta.validation.Valid;
import org.springframework.http.ResponseEntity;
import org.springframework.web.bind.annotation.GetMapping;
import org.springframework.web.bind.annotation.PathVariable;
import org.springframework.web.bind.annotation.PostMapping;
import org.springframework.web.bind.annotation.RequestBody;
import org.springframework.web.bind.annotation.RequestParam;
import org.springframework.web.bind.annotation.RestController;

import java.net.URI;
import java.util.List;

@RestController
public class OrderController {

    private final OrderService orders;

    public OrderController(OrderService orders) {
        this.orders = orders;
    }

    @PostMapping("/api/orders")
    public ResponseEntity<OrderDto> create(@Valid @RequestBody CreateOrderRequest request) {
        OrderDto created = orders.create(request);
        return ResponseEntity.created(URI.create("/api/orders/" + created.id())).body(created);
    }

    @GetMapping("/api/orders/{id}")
    public OrderDto get(@PathVariable long id) {
        return orders.get(id);
    }

    @GetMapping("/api/customers/{customerId}/orders")
    public PageResponse<OrderSummaryDto> forCustomer(@PathVariable long customerId,
                                                   @RequestParam(defaultValue = "0") int page,
                                                   @RequestParam(defaultValue = "20") int size) {
        return orders.forCustomer(customerId, Math.max(page, 0), clamp(size));
    }

    @GetMapping("/api/stats/top-products")
    public List<TopProductDto> topProducts(@RequestParam(defaultValue = "10") int limit) {
        return orders.topProducts(Math.min(limit, 100));
    }

    static int clamp(int size) {
        return Math.max(1, Math.min(size, 100));
    }
}
