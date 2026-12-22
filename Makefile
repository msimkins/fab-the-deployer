# SPDX-License-Identifier: BSD-3-Clause
UV ?= uv
GIT_REMOTE ?= origin
TAG_PREFIX ?= v

.DEFAULT_GOAL := help
.PHONY: help version sync lint format format-check test pre-commit check \
	bump-major bump-minor bump-patch changelog update-changelog release require-clean \
	build publish release-pypi clean

help: ## List available targets
	@awk 'BEGIN {FS = ":.*## "; printf "Usage: make <target>\n\nTargets:\n"} \
		/^[a-zA-Z0-9_-]+:.*## / {printf "  %-18s %s\n", $$1, $$2}' $(MAKEFILE_LIST)

version: ## Print the current project version
	@$(UV) version --short

sync: ## Install/sync runtime and development dependencies
	$(UV) sync

lint: ## Run Ruff lint checks
	$(UV) run ruff check .

format: ## Format code with Ruff
	$(UV) run ruff format .

format-check: ## Check formatting with Ruff
	$(UV) run ruff format --check .

test: ## Run the test suite
	$(UV) run pytest

pre-commit: ## Run all pre-commit hooks on all files
	$(UV) run pre-commit run --all-files

check: lint format-check test ## Run lint, format check, and tests

define bump_version
	@$(UV) version --bump $(1) --no-sync
	@new_version=$$($(UV) version --short); \
		git add pyproject.toml uv.lock; \
		git commit -m "Bump version to $(TAG_PREFIX)$$new_version"; \
		echo "Bumped version to $(TAG_PREFIX)$$new_version"
endef

bump-major: require-clean ## Bump the major version and commit
	$(call bump_version,major)

bump-minor: require-clean ## Bump the minor version and commit
	$(call bump_version,minor)

bump-patch: require-clean ## Bump the patch version and commit
	$(call bump_version,patch)

require-clean:
	@test -z "$$(git status --porcelain)" || { \
		echo "Working tree is not clean; commit or stash changes before releasing." >&2; \
		exit 1; \
	}

changelog: ## Move Unreleased changelog entries to the current version
	@$(UV) run python scripts/update_changelog.py --version $$($(UV) version --short) --date $$(date +%Y-%m-%d)

update-changelog: changelog ## Alias for changelog

release: require-clean ## Update changelog, tag the current version, and push to GitHub
	@version=$$($(UV) version --short); \
		tag="$(TAG_PREFIX)$$version"; \
		if git rev-parse -q --verify "refs/tags/$$tag" >/dev/null; then \
			echo "Tag $$tag already exists." >&2; \
			exit 1; \
		fi
	@$(MAKE) --no-print-directory check
	@set -e; \
		version=$$($(UV) version --short); \
		$(UV) run python scripts/update_changelog.py --version "$$version" --date "$$(date +%Y-%m-%d)"; \
		if ! git diff --quiet -- CHANGELOG.md; then \
			git add CHANGELOG.md; \
			git commit -m "Update changelog for $(TAG_PREFIX)$$version"; \
		fi
	@set -e; \
		version=$$($(UV) version --short); \
		tag="$(TAG_PREFIX)$$version"; \
		echo "Tagging $$tag"; \
		git tag -a "$$tag" -m "Release $$tag"; \
		git push "$(GIT_REMOTE)" HEAD; \
		git push "$(GIT_REMOTE)" "$$tag"; \
		echo "Released $$tag to $(GIT_REMOTE)."

build: ## Build source and wheel distributions into dist/
	rm -rf dist build *.egg-info
	$(UV) build

release-pypi: build ## Build and publish the release to PyPI
	$(UV) publish

publish: release-pypi ## Alias for release-pypi

clean: ## Remove build and distribution artifacts
	rm -rf dist build .pytest_cache .ruff_cache .mypy_cache *.egg-info
