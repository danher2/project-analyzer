package com.acme.orders.controller;

import org.springframework.web.bind.annotation.*;

@RestController
public class HealthController {
    @GetMapping({"/ping", "/healthz"})
    public String ping() { return "pong"; }
}
