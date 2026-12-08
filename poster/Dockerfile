FROM python:3.12-slim
RUN apt-get update && apt-get install -y --no-install-recommends ffmpeg tzdata && rm -rf /var/lib/apt/lists/*
WORKDIR /srv/app
COPY . /srv/app
ENV POSTER_DATA=/data PYTHONUNBUFFERED=1
CMD ["python", "app.py", "--no-browser"]
