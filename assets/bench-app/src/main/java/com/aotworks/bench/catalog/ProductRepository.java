package com.aotworks.bench.catalog;

import com.aotworks.bench.web.dto.PageResponse;
import com.aotworks.bench.web.dto.ProductDto;
import org.springframework.jdbc.core.RowMapper;
import org.springframework.jdbc.core.simple.JdbcClient;
import org.springframework.stereotype.Repository;

import java.math.BigDecimal;
import java.util.Optional;

@Repository
public class ProductRepository {

    private static final String SELECT = """
            select p.id, p.sku, p.name, p.description, c.slug, p.price_cents, p.stock
            from product p join category c on c.id = p.category_id
            """;
    private static final RowMapper<ProductDto> ROW = (rs, i) -> new ProductDto(
            rs.getLong(1), rs.getString(2), rs.getString(3), rs.getString(4), rs.getString(5),
            BigDecimal.valueOf(rs.getLong(6), 2), rs.getInt(7));

    private final JdbcClient jdbc;

    public ProductRepository(JdbcClient jdbc) {
        this.jdbc = jdbc;
    }

    public Optional<ProductDto> find(long id) {
        return jdbc.sql(SELECT + "where p.id = ?").param(id).query(ROW).optional();
    }

    public PageResponse<ProductDto> page(int page, int size) {
        var content = jdbc.sql(SELECT + "order by p.id limit ? offset ?")
                .params(size, (long) page * size).query(ROW).list();
        long total = jdbc.sql("select count(*) from product").query(Long.class).single();
        return new PageResponse<>(content, page, size, total);
    }

    public PageResponse<ProductDto> pageInCategory(String slug, int page, int size) {
        var content = jdbc.sql(SELECT + "where c.slug = ? order by p.id limit ? offset ?")
                .params(slug, size, (long) page * size).query(ROW).list();
        long total = jdbc.sql("select count(*) from product p join category c on c.id = p.category_id where c.slug = ?")
                .param(slug).query(Long.class).single();
        return new PageResponse<>(content, page, size, total);
    }

    public PageResponse<ProductDto> search(String q, int page, int size) {
        String pattern = "%" + q.toLowerCase() + "%";
        var content = jdbc.sql(SELECT + "where lower(p.name) like ? order by p.name limit ? offset ?")
                .params(pattern, size, (long) page * size).query(ROW).list();
        long total = jdbc.sql("select count(*) from product p where lower(p.name) like ?")
                .param(pattern).query(Long.class).single();
        return new PageResponse<>(content, page, size, total);
    }

    /** Price and name for an order line, if the product exists. */
    public Optional<PricedProduct> priced(long id) {
        return jdbc.sql("select id, name, price_cents from product where id = ?").param(id)
                .query((rs, i) -> new PricedProduct(rs.getLong(1), rs.getString(2), rs.getLong(3))).optional();
    }

    /** Atomically takes stock; false when there is not enough. */
    public boolean reserve(long id, int quantity) {
        return jdbc.sql("update product set stock = stock - ? where id = ? and stock >= ?")
                .params(quantity, id, quantity).update() == 1;
    }

    public record PricedProduct(long id, String name, long priceCents) {
    }
}
