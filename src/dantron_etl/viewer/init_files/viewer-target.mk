.PHONY: viewer
viewer: ## open the ETL viewer for this project in your browser (ctrl-c to stop)
	$(or $(wildcard .venv/bin/@@command@@),@@command@@) view
