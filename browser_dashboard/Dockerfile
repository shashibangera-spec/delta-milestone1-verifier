FROM python:3.12-slim
ENV PYTHONDONTWRITEBYTECODE=1 PYTHONUNBUFFERED=1
WORKDIR /app
COPY browser_dashboard/requirements.txt ./requirements.txt
RUN pip install --no-cache-dir -r requirements.txt
COPY browser_dashboard/main.py ./main.py
COPY aie_shadow_trade_api.py ./aie_shadow_trade_api.py
COPY aie_shadow_trade_manager.py ./aie_shadow_trade_manager.py
COPY options_oi_tracker.py ./options_oi_tracker.py
COPY options_oi ./options_oi
COPY browser_dashboard/__init__.py ./browser_dashboard/__init__.py
COPY browser_dashboard/auction_context.py ./browser_dashboard/auction_context.py
COPY amt_engine/__init__.py ./amt_engine/__init__.py
COPY amt_engine/playbook_v13.py ./amt_engine/playbook_v13.py
COPY amt_engine/playbook_v20.py ./amt_engine/playbook_v20.py
COPY amt_engine/nifty_v17.py ./amt_engine/nifty_v17.py
EXPOSE 8080
CMD ["sh", "-c", "exec uvicorn main:app --host 0.0.0.0 --port ${PORT:-8080}"]
