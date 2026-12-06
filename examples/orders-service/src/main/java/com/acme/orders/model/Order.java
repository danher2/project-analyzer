package com.acme.orders.model;

import jakarta.persistence.*;

@Entity
@Table(name = "orders")
public class Order {
    @Id private Long id;
    private String status;

    protected Order() {}
    public Order(CreateOrderRequest request) { this.status = "NEW"; }

    public Long getId() { return id; }
    public String getStatus() { return status; }
    public void setStatus(String status) { this.status = status; }
}
