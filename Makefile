.PHONY: demo exchange-demo reservation-demo recall-demo test test-exchange test-reservation test-recall compile clean

demo:
	python3 run_demo.py

exchange-demo:
	python3 run_exchange_demo.py

reservation-demo:
	python3 run_reservation_demo.py

recall-demo:
	python3 run_recall_demo.py

test:
	python3 run_tests.py

test-exchange:
	python3 -m unittest tests.test_exchange -v

test-reservation:
	python3 -m unittest tests.test_reservation -v

test-recall:
	python3 -m unittest tests.test_recall -v

compile:
	python3 -m py_compile anonlocker/*.py tests/*.py run_demo.py run_exchange_demo.py run_reservation_demo.py run_recall_demo.py run_tests.py

clean:
	find . -type d -name __pycache__ -exec rm -rf {} + 2>/dev/null || true
	rm -rf .pytest_cache
