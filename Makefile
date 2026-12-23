PYTHON ?= python
PYTEST ?= $(PYTHON) -m pytest
IMAGE ?= arthas-k8s-tool:phase65
DOCKER_PORT ?= 5005
DOCKER_SMOKE_TIMEOUT ?= 90
DOCKER_BUILTIN_CONTAINER ?= arthas-phase65-builtin-smoke
DOCKER_AGENTSCOPE_CONTAINER ?= arthas-phase65-agentscope-smoke
# Inside release-gate the host server already owns DOCKER_PORT for browser E2E,
# so the smoke container is published on a separate port.
RELEASE_GATE_DOCKER_PORT ?= 5010

.PHONY: install test lint run preflight test-builtin test-agentscope \
	test-release-contracts docker docker-run docker-smoke-builtin \
	docker-smoke-agentscope e2e-cpu-real release-gate loadtest lint-baseline-update cov \
	e2e-browser-install e2e-browser

install:
	$(PYTHON) -m pip install -r requirements.txt

preflight:
	$(PYTHON) tools/check_python_runtime.py
	$(PYTHON) tools/release_preflight.py --json

test:
	$(PYTEST) tests/ -v --tb=short

test-builtin:
	$(PYTHON) -c "import importlib.util; assert importlib.util.find_spec('agentscope') is None, 'builtin lane must not install AgentScope'"
	$(PYTEST) tests/ -q

test-agentscope:
	$(PYTHON) -c "import importlib.metadata; assert importlib.metadata.version('agentscope') == '2.0.4.post1'"
	CI_REQUIRE_AGENTSCOPE_RUNTIME=1 $(PYTEST) tests/test_agentscope_single_role_runtime.py -q

test-release-contracts:
	$(PYTEST) tests/test_docs_architecture_contract.py tests/test_release_manifest_contract.py tests/test_database_authority_schema.py tests/test_database_reset_tool.py tests/test_server_startup.py tests/test_release_preflight.py tests/test_cpu_release_e2e_contract.py -q

lint:
	$(PYTHON) tools/lint_baseline.py --baseline config/lint-baseline.json

# Re-baseline after paying down existing violations (never to silence new ones).
lint-baseline-update:
	$(PYTHON) tools/lint_baseline.py --update-baseline config/lint-baseline.json

# Coverage floor for the governed diagnosis core. The number comes from
# config/coverage-floor.json (the measured baseline); raise it as tests are
# added, never lower it to make a build pass.
COV_SCOPE ?= services/agent_harness,services/evidence_parsers,api,models
cov:
	$(PYTHON) tools/coverage_floor.py --check --scope $(COV_SCOPE)

run:
	$(PYTHON) server.py

docker:
	docker build -t $(IMAGE) .

docker-run:
	docker run -d --name arthas-tool -p $(DOCKER_PORT):5005 \
		-e SECRET_KEY=phase65-local-secret-key \
		-e ADMIN_PASSWORD=phase65-local-admin-password \
		-v $(CURDIR)/data:/app/data \
		$(IMAGE)

docker-smoke-builtin:
	docker build -t $(IMAGE)-builtin .
	docker run --rm $(IMAGE)-builtin python tools/check_python_runtime.py
	docker run --rm $(IMAGE)-builtin python -c "import importlib.util; assert importlib.util.find_spec('agentscope') is None"
	docker run --rm \
		-e SECRET_KEY=phase65-docker-secret-key \
		-e ADMIN_PASSWORD=phase65-docker-admin-password \
		-e DB_FILE=/tmp/phase65-preflight.db \
		-e OUTPUT_DIR=/tmp/phase65-profiler \
		$(IMAGE)-builtin python tools/release_preflight.py --json
	-docker rm -f $(DOCKER_BUILTIN_CONTAINER)
	docker run -d --name $(DOCKER_BUILTIN_CONTAINER) -p $(DOCKER_PORT):5005 \
		-e SECRET_KEY=phase65-docker-secret-key \
		-e ADMIN_PASSWORD=phase65-docker-admin-password \
		$(IMAGE)-builtin
	$(PYTHON) -c "import json,time,urllib.request; deadline=time.monotonic()+$(DOCKER_SMOKE_TIMEOUT); last=None; code='while time.monotonic() < deadline:\n try:\n  last=json.load(urllib.request.urlopen(\"http://127.0.0.1:$(DOCKER_PORT)/api/health\", timeout=3))\n  if last.get(\"ok\") is True and last.get(\"status\")==\"ready\" and last.get(\"runtime\")==\"builtin\": break\n except Exception as error: last=str(error)\n time.sleep(1)\nelse: raise SystemExit(f\"health timeout: {last}\")'; exec(code)"
	docker rm -f $(DOCKER_BUILTIN_CONTAINER)

docker-smoke-agentscope:
	docker build --build-arg INSTALL_AGENTSCOPE=true -t $(IMAGE)-agentscope .
	docker run --rm $(IMAGE)-agentscope python tools/check_python_runtime.py
	docker run --rm $(IMAGE)-agentscope python -c "import importlib.metadata; assert importlib.metadata.version('agentscope') == '2.0.4.post1'"
	docker run --rm \
		-e SECRET_KEY=phase65-docker-secret-key \
		-e ADMIN_PASSWORD=phase65-docker-admin-password \
		-e AGENT_ROLE_RUNTIME=agentscope \
		-e DB_FILE=/tmp/phase65-preflight.db \
		-e OUTPUT_DIR=/tmp/phase65-profiler \
		$(IMAGE)-agentscope python tools/release_preflight.py --json
	-docker rm -f $(DOCKER_AGENTSCOPE_CONTAINER)
	docker run -d --name $(DOCKER_AGENTSCOPE_CONTAINER) -p $(DOCKER_PORT):5005 \
		-e SECRET_KEY=phase65-docker-secret-key \
		-e ADMIN_PASSWORD=phase65-docker-admin-password \
		-e AGENT_ROLE_RUNTIME=agentscope \
		$(IMAGE)-agentscope
	$(PYTHON) -c "import json,time,urllib.request; deadline=time.monotonic()+$(DOCKER_SMOKE_TIMEOUT); last=None; code='while time.monotonic() < deadline:\n try:\n  last=json.load(urllib.request.urlopen(\"http://127.0.0.1:$(DOCKER_PORT)/api/health\", timeout=3))\n  if last.get(\"ok\") is True and last.get(\"status\")==\"ready\" and last.get(\"runtime\")==\"agentscope\": break\n except Exception as error: last=str(error)\n time.sleep(1)\nelse: raise SystemExit(f\"health timeout: {last}\")'; exec(code)"
	docker rm -f $(DOCKER_AGENTSCOPE_CONTAINER)

e2e-cpu-real:
	$(PYTHON) tools/run_cpu_release_e2e.py

release-gate:
	$(PYTHON) tools/check_python_runtime.py
	$(PYTHON) tools/check_docs_integrity.py --root docs --fail-on-broken-links --fail-on-active-duplicates
	$(MAKE) lint
	$(MAKE) test-release-contracts
	$(PYTEST) tests/test_agent_cpu_auto_execution.py tests/test_cpu_profiler_confirmation.py tests/test_cpu_task34_vertical_integration.py tests/test_cpu_evidence_report_memory.py tests/test_cpu_high_diagnosis_closed_loop.py -q
	$(MAKE) test-builtin
	DOCKER_PORT=$(RELEASE_GATE_DOCKER_PORT) $(MAKE) docker-smoke-builtin
	$(MAKE) e2e-browser
	$(MAKE) cov
	git diff --check

loadtest:
	locust -f tests/load/locustfile.py --config tests/load/locust.conf

# Browser regression (Playwright). Requires a running server at BASE_URL and
# TEST_USER/TEST_PASS in the environment; there are no default credentials.
# Set E2E_BROWSER_CHANNEL=chrome to use an installed browser instead of
# Playwright's bundled Chromium.
e2e-browser-install:
	cd e2e-test && npm ci && npx playwright install --with-deps chromium

e2e-browser:
	cd e2e-test && npm ci && npx playwright test
