.PHONY: help up down logs init-db seed test lint fmt check

help:
	@echo "up        start postgres + redis + gateway"
	@echo "init-db   create tables"
	@echo "seed      load demo org/team/keys/models/prices"
	@echo "test      run unit tests"
	@echo "check     lint + tests"

up:
	docker compose up -d --build

down:
	docker compose down

logs:
	docker compose logs -f gateway

init-db:
	python -m scripts.init_db

seed:
	python -m scripts.seed

test:
	python -m pytest -q

lint:
	ruff check .
	ruff format --check .

fmt:
	ruff check --fix .
	ruff format .

check: lint test
