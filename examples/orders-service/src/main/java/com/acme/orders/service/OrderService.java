package com.acme.orders.service;
public interface OrderService {
    List<OrderDto> findAll(String status);
    OrderDto findById(Long id);
    OrderDto create(CreateOrderRequest request);
    void cancel(Long id);
}
