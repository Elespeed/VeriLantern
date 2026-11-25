VERILANTERN ?= verilantern
VERILANTERN_CONFIG ?= verilantern.toml
TB ?= smoke

.PHONY: run-batch
run-batch:
	$(VERILANTERN) run "$(TB)" --config "$(VERILANTERN_CONFIG)"
