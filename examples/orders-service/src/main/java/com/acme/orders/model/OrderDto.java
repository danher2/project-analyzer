package com.acme.orders.model;

/** What the API returns for an order. */
public record OrderDto(Long id, String status) {
    public OrderDto(Order o) { this(o.getId(), o.getStatus()); }
}
