SHELL := /bin/bash

export NO_MKDOCS_2_WARNING := true

.PHONY: demo-sphinx demo-mkdocs docs-serve docs-build docs-tests install-docs install-tests llms-full

# dependency groups live in pyproject.toml `[dependency-groups]`; `uv pip` installs into the active virtualenv
PIP := uv pip

install-docs:
	$(PIP) install -e ".[audit]" -q --group docs --group docs-sphinx --group docs-mkdocs

install-tests:
	$(PIP) install -e ".[audit]" -q --group tests

demo-sphinx:
	cd demo-docs/sphinx && make html SPHINXBUILD="python3 -m sphinx"

demo-mkdocs:
	cd demo-docs/mkdocs && python3 -m mkdocs build --strict

llms-full:
	python3 .github/scripts/generate_llms_full.py

docs-build: install-docs demo-sphinx demo-mkdocs llms-full
	python3 -m mkdocs build --strict
	cp -r demo-docs/sphinx/build/html/. site/demo-sphinx/
	cp -r demo-docs/mkdocs/site/. site/demo-mkdocs/

docs-serve: docs-build
	python3 -m http.server 8000 --directory site --bind 127.0.0.1

docs-tests: install-tests
	find tests/docs -name "test_*.py" -delete
	python3 -m phmdoctest README.md -s "phmdoctest:skip" --outfile tests/integration/test_readme.py
	for md in $$(find docs -name "*.md" -not -path "*/_*" | sort); do \
		name="$${md#docs/}"; name="$${name%.md}"; name="$${name//\//_}"; name="$${name//-/_}"; \
		python3 -m phmdoctest "$$md" -s "phmdoctest:skip" --outfile "tests/docs/test_$${name}.py"; \
	done
