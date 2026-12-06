package com.acme.orders.model;

import java.util.List;

/** Body of POST /api/v1/orders. */
public record CreateOrderRequest(String customerId, List<Item> items) {
    public record Item(String sku, int qty) {}
}
