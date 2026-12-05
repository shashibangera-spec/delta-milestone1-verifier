FROM python:3.12-slim
WORKDIR /app
COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt
COPY oi_metrics.py .
COPY milestone1_delta_verify.py .
COPY continuous_collector.py .
COPY scripts/collect_nifty_options.py ./scripts/collect_nifty_options.py
COPY scripts/collect_xaut_candles.py ./scripts/collect_xaut_candles.py
COPY scripts/collect_xaut_options.py ./scripts/collect_xaut_options.py
COPY options_oi_tracker.py .
COPY options_oi ./options_oi
COPY amt_engine ./amt_engine
COPY Dockerfile ./Dockerfile
COPY tests ./tests
RUN python -m unittest tests/test_continuous_collector.py
RUN python -m unittest tests/test_strike_slice_unittest.py
RUN python -m unittest tests/test_shadow_v20_source_endpoint.py
RUN python -m unittest tests/test_shadow_v20_image_packaging.py
ENV PYTHONUNBUFFERED=1
CMD ["python", "continuous_collector.py"]
