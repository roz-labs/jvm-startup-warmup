package com.aotworks.bench.order;

import com.aotworks.bench.web.dto.OrderDto;
import com.aotworks.bench.web.dto.OrderSummaryDto;
import com.aotworks.bench.web.dto.PageResponse;
import com.aotworks.bench.web.dto.TopProductDto;
import org.springframework.jdbc.core.RowMapper;
import org.springframework.jdbc.core.simple.JdbcClient;
import org.springframework.jdbc.support.GeneratedKeyHolder;
import org.springframework.stereotype.Repository;

import java.math.BigDecimal;
import java.time.OffsetDateTime;
import java.util.List;
import java.util.Optional;

@Repository
public class OrderRepository {

    private static final RowMapper<OrderSummaryDto> SUMMARY = (rs, i) -> new OrderSummaryDto(
            rs.getLong(1), rs.getString(2), rs.getObject(3, OffsetDateTime.class).toInstant(),
            BigDecimal.valueOf(rs.getLong(4), 2));

    private final JdbcClient jdbc;

    public OrderRepository(JdbcClient jdbc) {
        this.jdbc = jdbc;
    }

    public Optional<String> customerEmail(long customerId) {
        return jdbc.sql("select email from customer where id = ?").param(customerId).query(String.class).optional();
    }

    public long insertOrder(long customerId, OrderStatus status, OffsetDateTime createdAt, long totalCents) {
        var keys = new GeneratedKeyHolder();
        jdbc.sql("insert into purchase_order (customer_id, status, created_at, total_cents) values (?, ?, ?, ?)")
                .params(customerId, status.name(), createdAt, totalCents)
                .update(keys, "id");
        return keys.getKeyAs(Long.class);
    }

    public void insertLine(long orderId, long productId, int quantity, long unitPriceCents) {
        jdbc.sql("insert into order_line (order_id, product_id, quantity, unit_price_cents) values (?, ?, ?, ?)")
                .params(orderId, productId, quantity, unitPriceCents).update();
    }

    public Optional<OrderDto> findDetailed(long id) {
        List<OrderDto.Line> lines = jdbc.sql("""
                        select l.product_id, p.name, l.quantity, l.unit_price_cents
                        from order_line l join product p on p.id = l.product_id
                        where l.order_id = ? order by l.id""")
                .param(id)
                .query((rs, i) -> new OrderDto.Line(rs.getLong(1), rs.getString(2), rs.getInt(3),
                        BigDecimal.valueOf(rs.getLong(4), 2)))
                .list();
        return jdbc.sql("""
                        select o.id, o.customer_id, c.email, o.status, o.created_at, o.total_cents
                        from purchase_order o join customer c on c.id = o.customer_id
                        where o.id = ?""")
                .param(id)
                .query((rs, i) -> new OrderDto(rs.getLong(1), rs.getLong(2), rs.getString(3), rs.getString(4),
                        rs.getObject(5, OffsetDateTime.class).toInstant(), BigDecimal.valueOf(rs.getLong(6), 2), lines))
                .optional();
    }

    public PageResponse<OrderSummaryDto> forCustomer(long customerId, int page, int size) {
        var content = jdbc.sql("""
                        select id, status, created_at, total_cents from purchase_order
                        where customer_id = ? order by created_at desc, id desc limit ? offset ?""")
                .params(customerId, size, (long) page * size).query(SUMMARY).list();
        long total = jdbc.sql("select count(*) from purchase_order where customer_id = ?")
                .param(customerId).query(Long.class).single();
        return new PageResponse<>(content, page, size, total);
    }

    public long maxId() {
        return jdbc.sql("select coalesce(max(id), 0) from purchase_order").query(Long.class).single();
    }

    public List<TopProductDto> topProducts(long minOrderId, int limit) {
        return jdbc.sql("""
                        select p.id, p.name, sum(l.quantity), sum(l.quantity * l.unit_price_cents)
                        from order_line l join product p on p.id = l.product_id
                        where l.order_id > ?
                        group by p.id, p.name
                        order by sum(l.quantity) desc, p.id
                        limit ?""")
                .params(minOrderId, limit)
                .query((rs, i) -> new TopProductDto(rs.getLong(1), rs.getString(2), rs.getLong(3), rs.getLong(4)))
                .list();
    }
}
