FROM python:3.13-slim
WORKDIR /app
COPY app.py gform_filler.py hook.py ./
ENV PORT=8080 GFORM_FILLER_STATE=/data
EXPOSE 8080
CMD ["python3", "app.py"]
