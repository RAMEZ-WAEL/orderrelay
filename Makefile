# Every target is a thin alias for tools/orderrelay.py, which also works without Make.
RUN = python3 tools/orderrelay.py

.PHONY: doctor demo credentials replay recover test verify lint stop remove package
doctor demo credentials replay recover test verify lint stop remove package:
	@$(RUN) $@
