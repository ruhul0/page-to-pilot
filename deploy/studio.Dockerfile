FROM python:3.14-slim
RUN pip install --no-cache-dir "cryptography==50.0.2" "requests>=2.32,<3"
