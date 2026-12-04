APP := payments-go
VERSION ?= 1.4.0

run-review:
	APP_ENV=review CONFIG_FILE=config/config.review.yaml go run ./cmd/server

run-prod:
	APP_ENV=prod CONFIG_FILE=config/config.prod.yaml go run ./cmd/server

build:
	go build -ldflags "-X main.version=$(VERSION)" -o bin/$(APP) ./cmd/server
