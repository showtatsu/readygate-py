VERSION ?= $(shell git describe --tags --always --dirty 2>/dev/null || echo dev)
PREFIX  ?= /usr/local
DESTDIR ?=
PYTHON  ?= python3
NAME    := readygate-$(VERSION)

.PHONY: all build test e2e lint install dist clean

all: build

# bin/readygate is a single executable zip file (Python zipapp) that needs
# only the Python 3 standard library.
build:
	rm -rf build && mkdir -p build bin
	cp -r src/readygate build/
	rm -rf build/readygate/__pycache__
	sed -i 's/^__version__ = .*/__version__ = "$(VERSION)"/' build/readygate/__init__.py
	printf 'import sys\nfrom readygate.cli import main\nsys.exit(main())\n' > build/__main__.py
	$(PYTHON) -m zipapp build -p '/usr/bin/python3 -I' -o bin/readygate && chmod 0755 bin/readygate
	cp tools/rgprobe.py bin/rgprobe && chmod 0755 bin/rgprobe

lint:
	$(PYTHON) -m compileall -q src tests tools
	@if command -v ruff >/dev/null; then ruff check .; else echo "ruff not installed; skipped"; fi

test:
	PYTHONPATH=src $(PYTHON) -m unittest -v tests.test_unit

e2e:
	PYTHONPATH=src $(PYTHON) -m unittest -v tests.test_e2e

install: build
	install -D -m 0755 bin/readygate $(DESTDIR)$(PREFIX)/bin/readygate
	install -D -m 0644 packaging/readygate.service $(DESTDIR)/etc/systemd/system/readygate.service
	install -D -m 0644 packaging/readygate.sysusers $(DESTDIR)/usr/lib/sysusers.d/readygate.conf
	@if [ -e $(DESTDIR)/etc/readygate/readygate.conf ]; then \
		echo "keeping existing /etc/readygate/readygate.conf"; \
	else \
		install -D -m 0644 packaging/readygate.conf $(DESTDIR)/etc/readygate/readygate.conf; \
	fi

dist: build
	rm -rf dist/$(NAME) && mkdir -p dist/$(NAME)
	cp bin/readygate bin/rgprobe README.md dist/$(NAME)/
	cp -r packaging docs dist/$(NAME)/
	tar -C dist -czf dist/$(NAME).tar.gz $(NAME)
	cd dist && sha256sum $(NAME).tar.gz > $(NAME).tar.gz.sha256

clean:
	rm -rf build bin dist
