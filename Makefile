.PHONY: tests help install venv lint isort tcheck build commit-checks prepare gitleaks distcheck pypibuild pypipush docker update-all-dockerhub-readmes
SHELL := /usr/bin/bash
.SHELLFLAGS := -ec
.ONESHELL:


help:
	@printf "\ninstall\n\tinstall requirements\n"
	@printf "\nisort\n\tmake isort import corrections\n"
	@printf "\nlint\n\tmake linter check with black\n"
	@printf "\ntcheck\n\tmake static type checks with mypy\n"
	@printf "\ntests\n\tLaunch tests\n"
	@printf "\nprepare\n\tLaunch tests and commit-checks\n"
	@printf "\ncommit-checks\n\trun pre-commit checks on all files\n"
	@printf "\npypibuild\n\tbuild package for pypi\n"
	@printf "\npypipush\n\tpush package to pypi\n"
	@printf "\ndocker\n\tbuild docker image\n"
	@printf "\nupdate-all-dockerhub-readmes \n\tupdate Docker Hub repo description from DOCKERHUB_OVERVIEW.md\n"


# check for "CI" not in os.environ || "GITHUB_RUN_ID" not in os.environ
venv_activated=if [ -z $${VIRTUAL_ENV+x} ] && [ -z $${GITHUB_RUN_ID+x} ] ; then printf "activating venv...\n" ; source .venv/bin/activate ; else printf "venv already activated or GITHUB_RUN_ID=$${GITHUB_RUN_ID} is set\n"; fi

install: venv

venv: .venv/touchfile

.venv/touchfile: requirements.txt requirements-dev.txt requirements-build.txt
	@if [ -z "$${GITHUB_RUN_ID}" ]; then \
		test -d .venv || python3.14 -m venv .venv; \
		source .venv/bin/activate; \
		pip install -r requirements-build.txt; \
		pip install -e .; \
		touch .venv/touchfile; \
	else \
		echo "Skipping venv setup because GITHUB_RUN_ID is set"; \
	fi


tests: venv
	@$(venv_activated)
	pytest .

lint: venv
	@$(venv_activated)
	black -l 120 .

isort: venv
	@$(venv_activated)
	isort .

tcheck: venv
	@$(venv_activated)
	mypy .

gitleaks: venv .git/hooks/pre-commit
	@$(venv_activated)
	pre-commit run --hook-stage manual gitleaks-history
	pre-commit run --hook-stage manual gitleaks-tree

.git/hooks/pre-commit: venv
	@$(venv_activated)
	pre-commit install

commit-checks: .git/hooks/pre-commit
	@$(venv_activated)
	pre-commit run --all-files

prepare: tests commit-checks

PKG_SOURCES := $(shell find networkmgmt -type f -not -path '*/__pycache__/*')
VENV_DEPS := requirements.txt requirements-dev.txt requirements-build.txt

VERSION := $(shell $(venv_activated) > /dev/null 2>&1 && hatch version 2>/dev/null || echo HATCH_NOT_FOUND)

dist/networkmgmt-$(VERSION).tar.gz dist/networkmgmt-$(VERSION)-py3-none-any.whl dist/.touchfile: $(PKG_SOURCES) $(VENV_DEPS) pyproject.toml
	@printf "VERSION: $(VERSION)\n"
	@$(venv_activated)
	hatch build --clean
	@touch dist/.touchfile


# Refuses to let a build artifact leave the machine if it carries a git-crypt
# protected path (those are PLAINTEXT in the working tree) or any file outside
# the allowlist that pyproject.toml declares. Gates `pypibuild` and `pypipush`.
distcheck: venv dist/networkmgmt-$(VERSION).tar.gz dist/networkmgmt-$(VERSION)-py3-none-any.whl
	@$(venv_activated)
	python repo_scripts/check_dist_secrets.py

pypibuild: distcheck

dist/.touchfile_push: dist/networkmgmt-$(VERSION).tar.gz dist/networkmgmt-$(VERSION)-py3-none-any.whl
	@$(venv_activated)
	$(MAKE) distcheck
	hatch publish -r main
	@touch dist/.touchfile_push

pypipush: venv dist/.touchfile_push

DOCKER_IMAGE := networkmgmt

build:
	repo_scripts/check_build_context.sh
	docker build -t $(DOCKER_IMAGE):latest .

docker: venv
	@$(venv_activated)
	repo_scripts/check_build_context.sh
	docker build -t $(DOCKER_IMAGE):$(VERSION) -t $(DOCKER_IMAGE):latest .

update-all-dockerhub-readmes:
	@AUTH=$$(jq -r '.auths["https://index.docker.io/v1/"].auth' ~/.docker/config.json | base64 -d) && \
	USERNAME=$$(echo "$$AUTH" | cut -d: -f1) && \
	PASSWORD=$$(echo "$$AUTH" | cut -d: -f2-) && \
	TOKEN=$$(curl -s -X POST https://hub.docker.com/v2/users/login/ \
	  -H "Content-Type: application/json" \
	  -d '{"username":"'"$$USERNAME"'","password":"'"$$PASSWORD"'"}' \
	  | jq -r '.token // empty') && \
	if [ -z "$$TOKEN" ]; then echo "Docker Hub login failed (no token returned)" >&2; exit 1; fi && \
	RC=0 && \
	for mapping in \
	  ".:xomoxcc/networkmgmt"; do \
	  DIR=$$(echo "$$mapping" | cut -d: -f1) && \
	  REPO=$$(echo "$$mapping" | cut -d: -f2) && \
	  FILE="$$DIR/DOCKERHUB_OVERVIEW.md" && \
	  if [ -f "$$FILE" ]; then \
	    CHARS=$$(wc -m < "$$FILE") && \
	    echo "Updating $$REPO from $$FILE ($$CHARS chars)..." && \
	    if [ "$$CHARS" -gt 25000 ]; then echo "  WARNING: exceeds Docker Hub full_description limit of 25000 chars" >&2; fi && \
	    RESP=$$(curl -s -w '\n%{http_code}' -X PATCH "https://hub.docker.com/v2/repositories/$$REPO/" \
	      -H "Authorization: Bearer $$TOKEN" \
	      -H "Content-Type: application/json" \
	      -d "{\"full_description\": $$(jq -Rs . "$$FILE")}") && \
	    CODE=$$(printf '%s\n' "$$RESP" | tail -n1) && \
	    BODY=$$(printf '%s\n' "$$RESP" | sed '$$d') && \
	    if [ "$$CODE" = "200" ]; then \
	      printf '%s\n' "$$BODY" | jq -r '"  Updated: \(.full_description | length) chars"'; \
	    else \
	      echo "  FAILED: HTTP $$CODE" >&2; printf '%s\n' "$$BODY" >&2; RC=1; \
	    fi; \
	  else \
	    echo "Skipping $$REPO - $$FILE not found"; \
	  fi; \
	done; \
	exit $$RC