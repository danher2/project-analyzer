# Orders Service

[![pipeline](https://gitlab.acme/badge.svg)](https://gitlab.acme)

The Orders Service owns the lifecycle of customer orders. It validates stock with the
Inventory API, stores orders in PostgreSQL and publishes order events to Kafka.

## Running locally
./gradlew bootRun
