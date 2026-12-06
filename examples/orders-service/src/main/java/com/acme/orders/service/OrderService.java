package com.acme.orders.service;

import com.acme.orders.model.CreateOrderRequest;
import com.acme.orders.model.OrderDto;
import java.util.List;

public interface OrderService {
    List<OrderDto> findAll(String status);
    OrderDto findById(Long id);
    OrderDto create(CreateOrderRequest request);
    void cancel(Long id);
}
