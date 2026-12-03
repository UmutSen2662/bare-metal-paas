PYTHON := ./backend/venv/bin/python
PIP := ./backend/venv/bin/pip
MANAGE := $(PYTHON) backend/manage.py
VENV := backend/venv

.PHONY: all dev install update venv clean test lint check

# Default target
all: dev

# Ensure venv exists
$(VENV): backend/requirements.txt
	@echo "Creating Python Virtual Environment..."
	test -d $(VENV) || python3 -m venv $(VENV)
	$(PIP) install -r backend/requirements.txt
	@touch $(VENV)

# Alias for venv creation
venv: $(VENV)

# Install the PaaS (Root required)
install: venv
	@echo "Starting Installation..."
	@sudo $(MANAGE) install

# Update the PaaS (Root required)
update:
	@echo "Pulling latest code..."
	@git pull
	@$(MAKE) venv
	@echo "Running Update Script..."
	@sudo $(MANAGE) update

# Run in Development Mode
dev: venv
	@echo "Starting Development Server..."
	@sudo $(MANAGE) dev

# Run the unprivileged test suite
test: venv
	@$(PIP) install -q -r backend/requirements-dev.txt
	@$(PYTHON) -m pytest

# Lint the backend
lint: venv
	@$(PIP) install -q -r backend/requirements-dev.txt
	@$(VENV)/bin/ruff check backend
	@$(VENV)/bin/ruff format --check backend

# What CI runs
check: lint test

# Clean up venv and artifacts
clean:
	rm -rf $(VENV)
	rm -rf frontend/dist
	rm -rf frontend/node_modules
	rm -rf backend/.pytest_cache backend/.ruff_cache
	rm -rf backend/__pycache__ backend/tests/__pycache__
