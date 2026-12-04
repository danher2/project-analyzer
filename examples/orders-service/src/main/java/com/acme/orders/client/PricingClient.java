package com.acme.orders.client;

@Component
public class PricingClient {
    private final RestTemplate restTemplate;
    @Value("${clients.pricing.url}")
    private String baseUrl;

    public PricingClient(RestTemplate restTemplate) { this.restTemplate = restTemplate; }

    public BigDecimal priceFor(String sku) {
        return get("/api/prices/" + sku, BigDecimal.class);
    }

    public Discount discountFor(String customerId) {
        return get("/api/discounts?customer=" + customerId, Discount.class);
    }

    private <T> T get(String path, Class<T> type) {
        return restTemplate.getForObject(baseUrl + path, type);
    }
}
