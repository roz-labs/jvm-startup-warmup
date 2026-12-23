package com.aotworks.bench.order;

import com.aotworks.bench.catalog.ProductRepository;
import com.aotworks.bench.web.ConflictException;
import com.aotworks.bench.web.NotFoundException;
import com.aotworks.bench.web.dto.CreateOrderRequest;
import com.aotworks.bench.web.dto.OrderDto;
import com.aotworks.bench.web.dto.OrderSummaryDto;
import com.aotworks.bench.web.dto.PageResponse;
import com.aotworks.bench.web.dto.TopProductDto;
import org.springframework.stereotype.Service;
import org.springframework.transaction.annotation.Transactional;

import java.math.BigDecimal;
import java.time.OffsetDateTime;
import java.time.ZoneOffset;
import java.time.temporal.ChronoUnit;
import java.util.ArrayList;
import java.util.List;

@Service
public class OrderService {

    static final long TOP_PRODUCTS_WINDOW = 1_000;

    private final OrderRepository orders;
    private final ProductRepository products;

    public OrderService(OrderRepository orders, ProductRepository products) {
        this.orders = orders;
        this.products = products;
    }

    @Transactional
    public OrderDto create(CreateOrderRequest request) {
        String email = orders.customerEmail(request.customerId())
                .orElseThrow(() -> new NotFoundException("customer " + request.customerId()));
        List<OrderDto.Line> lines = new ArrayList<>(request.lines().size());
        long total = 0;
        for (CreateOrderRequest.Line line : request.lines()) {
            ProductRepository.PricedProduct p = products.priced(line.productId())
                    .orElseThrow(() -> new NotFoundException("product " + line.productId()));
            if (!products.reserve(p.id(), line.quantity())) {
                throw new ConflictException("insufficient stock for product " + line.productId());
            }
            lines.add(new OrderDto.Line(p.id(), p.name(), line.quantity(), BigDecimal.valueOf(p.priceCents(), 2)));
            total += p.priceCents() * line.quantity();
        }
        OffsetDateTime now = OffsetDateTime.now(ZoneOffset.UTC).truncatedTo(ChronoUnit.MICROS);
        long id = orders.insertOrder(request.customerId(), OrderStatus.NEW, now, total);
        for (OrderDto.Line l : lines) {
            orders.insertLine(id, l.productId(), l.quantity(), l.unitPrice().movePointRight(2).longValueExact());
        }
        return new OrderDto(id, request.customerId(), email, OrderStatus.NEW.name(), now.toInstant(),
                BigDecimal.valueOf(total, 2), lines);
    }

    @Transactional(readOnly = true)
    public OrderDto get(long id) {
        return orders.findDetailed(id).orElseThrow(() -> new NotFoundException("order " + id));
    }

    @Transactional(readOnly = true)
    public PageResponse<OrderSummaryDto> forCustomer(long customerId, int page, int size) {
        return orders.forCustomer(customerId, page, size);
    }

    /**
     * Best sellers over the most recent 1000 orders. The window keeps the
     * cost of this aggregate constant while the load generator keeps creating orders; an
     * aggregate over all orders would get slower every second and the warmup curve would
     * measure data growth instead of JVM warmup.
     */
    @Transactional(readOnly = true)
    public List<TopProductDto> topProducts(int limit) {
        long minOrderId = Math.max(0, orders.maxId() - TOP_PRODUCTS_WINDOW);
        return orders.topProducts(minOrderId, limit);
    }
}
