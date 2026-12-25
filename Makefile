# Every target is a thin alias for tools/orderrelay.py, which also works without Make.
RUN = python3 tools/orderrelay.py
COMMANDS = doctor demo credentials replay recover test verify failures workload load lint stop remove package

.PHONY: $(COMMANDS)
$(COMMANDS):
	@$(RUN) $@
