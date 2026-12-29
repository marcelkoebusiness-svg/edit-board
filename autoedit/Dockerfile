FROM python:3.13-slim
RUN apt-get update && apt-get install -y --no-install-recommends ffmpeg poppler-utils curl bzip2 fontconfig fonts-noto-cjk fonts-noto-core libfribidi0 libgl1 libglib2.0-0 && rm -rf /var/lib/apt/lists/*
WORKDIR /srv
COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt
# the two speech models are part of the image, so waking up is quick and nothing has to be downloaded on the day itself
ENV AIRLEARN_MODELS=/models
RUN mkdir -p /models && cd /models && for m in sherpa-onnx-nemo-parakeet-tdt-0.6b-v3-int8 sherpa-onnx-whisper-turbo; do \
  curl -fsSL -o m.tar.bz2 https://github.com/k2-fsa/sherpa-onnx/releases/download/asr-models/$m.tar.bz2 && tar xjf m.tar.bz2 && rm m.tar.bz2; done \
  && rm -rf /models/*/test_wavs
COPY . /srv
ENV PYTHONUNBUFFERED=1
CMD ["python", "service.py"]
