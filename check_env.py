import os
os.environ.setdefault("KERAS_BACKEND", "torch")  # must be set before importing keras

import torch
import easyocr
import keras
import transformers
from PIL import Image

print("torch:", torch.__version__)
print("keras:", keras.__version__, "backend:", keras.backend.backend())
print("transformers:", transformers.__version__)
print("easyocr imported OK")
print("all imports OK")