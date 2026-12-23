# AEGIS AI — Root Makefile
# Delegates to each component's own Makefile / scripts.

COMPOSE := docker compose -f infrastructure/docker/docker-compose.dev.yml

.PHONY: help setup dev test lint build up down logs clean

help: ## Show this help (default target)
	@echo "AEGIS AI"
	@echo ""
	@grep -E '^[a-zA-Z_-]+:.*?## .*$$' $(MAKEFILE_LIST) | \
		awk 'BEGIN {FS = ":.*?## "}; {printf "  %-12s %s\n", $$1, $$2}'

setup: ## Install all components (backend deps + frontend deps)
	$(MAKE) -C backend setup
	cd frontend && npm ci

dev: up ## Start the dev stack via docker compose

test: ## Run backend tests (+ frontend tests if a test script exists)
	$(MAKE) -C backend test
	@if node -e "process.exit(require('./frontend/package.json').scripts?.test?0:1)"; then \
		cd frontend && npm test -- --watchAll=false; \
	else echo "frontend tests: none configured (no test script in frontend/package.json)"; fi

lint: ## Lint backend (+ frontend if a lint script exists)
	$(MAKE) -C backend lint
	@if node -e "process.exit(require('./frontend/package.json').scripts?.lint?0:1)"; then \
		cd frontend && npm run lint; \
	else echo "frontend lint: none configured (no lint script in frontend/package.json)"; fi

build: ## Build all production images (repo-root build context for both)
	# Both Dockerfiles COPY paths prefixed backend/ resp. frontend/, so the
	# build context MUST be the repo root (backend/Makefile's build target
	# uses backend/ as context and cannot build backend/Dockerfile).
	docker build -f backend/Dockerfile -t aegis-backend:latest .
	docker build -f frontend/Dockerfile \
		--build-arg NEXT_PUBLIC_API_URL=$${NEXT_PUBLIC_API_URL:-http://localhost:8000} \
		-t aegis-frontend:latest .

up: ## Start the full dev stack (postgres, redis, backend, frontend)
	$(COMPOSE) up -d --build

down: ## Stop the dev stack
	$(COMPOSE) down

logs: ## Tail stack logs
	$(COMPOSE) logs -f

clean: ## Clean backend artefacts + docker stack volumes
	$(MAKE) -C backend clean
	$(COMPOSE) down -v --remove-orphans
