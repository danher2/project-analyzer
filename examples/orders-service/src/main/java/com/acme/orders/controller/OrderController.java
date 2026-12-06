package com.acme.orders.controller;

import com.acme.orders.model.CreateOrderRequest;
import com.acme.orders.model.OrderDto;
import com.acme.orders.service.OrderService;
import java.util.List;
import org.springframework.http.ResponseEntity;
import org.springframework.web.bind.annotation.*;
import lombok.RequiredArgsConstructor;

/** REST API for orders. */
@RestController
@RequestMapping("/api/v1/orders")
@RequiredArgsConstructor
public class OrderController {

    private final OrderService orderService;

    // GET all orders, e.g. "http://example" in a comment {
    @GetMapping
    public List<OrderDto> list(@RequestParam(required = false) String status) {
        return orderService.findAll(status);
    }

    @GetMapping("/{id}")
    public OrderDto get(@PathVariable Long id) {
        return orderService.findById(id);
    }

    @PostMapping(consumes = "application/json")
    public ResponseEntity<OrderDto> create(@Valid @RequestBody CreateOrderRequest request) {
        if (request == null) { throw new IllegalArgumentException("x"); }
        return ResponseEntity.ok(orderService.create(request));
    }

    @RequestMapping(value = "/{id}/cancel", method = RequestMethod.PUT)
    public void cancel(@PathVariable("id") Long id) {
        orderService.cancel(id);
    }
}
