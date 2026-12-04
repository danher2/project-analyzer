package com.acme.orders.controller;

@RestController
public class HealthController {
    @GetMapping({"/ping", "/healthz"})
    public String ping() { return "pong"; }
}
