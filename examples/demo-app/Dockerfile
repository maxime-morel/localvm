FROM python:3.12-slim
WORKDIR /app
COPY app.py test_app.py ./
RUN useradd --create-home app
USER app
EXPOSE 9010
CMD ["python", "app.py"]
