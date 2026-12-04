package com.acme.orders.client;
@FeignClient(name = "inventory", url = "${clients.inventory.url}")
public interface InventoryClient {
    @GetMapping("/api/stock/{sku}")
    boolean checkStock(@PathVariable String sku, @RequestParam int qty);
}
