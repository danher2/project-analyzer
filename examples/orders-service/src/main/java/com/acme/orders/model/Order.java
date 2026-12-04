package com.acme.orders.model;
@Entity
@Table(name = "orders")
public class Order { @Id private Long id; private String status; }
