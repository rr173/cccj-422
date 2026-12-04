.PHONY: demo test compile clean

demo:
	python3 run_demo.py

test:
	python3 run_tests.py

compile:
	python3 -m py_compile anonlocker/*.py tests/*.py run_demo.py run_tests.py

clean:
	find . -type d -name __pycache__ -exec rm -rf {} + 2>/dev/null || true
	rm -rf .pytest_cache
