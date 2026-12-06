package com.acme.orders.messaging;

/** Message received on the payments topic. */
public record PaymentEvent(Long orderId, String status) {}
