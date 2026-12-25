ELANTIO ?= elantio
ELANTIO_CONFIG ?= elantio.toml
TB ?= smoke

.PHONY: run-batch
run-batch:
	$(ELANTIO) run "$(TB)" --config "$(ELANTIO_CONFIG)"
