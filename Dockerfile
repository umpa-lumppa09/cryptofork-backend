FROM python:3.13-slim
WORKDIR /app
COPY server.py community.py auth.py author_replies.py publication_catalog.py publications.json /app/
ENV PYTHONUNBUFFERED=1
EXPOSE 8080
CMD ["python", "server.py"]
