package com.acme.orders.client;

import org.springframework.cloud.openfeign.FeignClient;
import org.springframework.web.bind.annotation.*;

@FeignClient(name = "inventory", url = "${clients.inventory.url}")
public interface InventoryClient {
    @GetMapping("/api/stock/{sku}")
    boolean checkStock(@PathVariable String sku, @RequestParam int qty);
}
