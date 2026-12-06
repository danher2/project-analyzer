package com.acme.orders.model;

import java.math.BigDecimal;

/** A customer discount returned by the pricing service. */
public record Discount(String customerId, BigDecimal percent) {}
