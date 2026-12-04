"""Volti, tutto in casa: trova i visi in una foto e ne calcola l'impronta (128 numeri).

Usa i due modelli ufficiali di OpenCV (YuNet per trovare il viso, SFace per l'impronta), scaricati
una volta in <data_dir>/models/faces e verificati con l'hash. Nessuna immagine esce dal server.
"""

import hashlib
import logging
import threading
import urllib.request
from dataclasses import dataclass
from pathlib import Path

import numpy as np

from . import net

log = logging.getLogger("jarvis.faces")

ZOO = "https://github.com/opencv/opencv_zoo/raw/main/models/"
MODELS = {
    "face_detection_yunet_2023mar.onnx": ("face_detection_yunet/", "8f2383e4dd3cfbb4553ea8718107fc0423210dc964f9f4280604804ed2552fa4"),
    "face_recognition_sface_2021dec.onnx": ("face_recognition_sface/", "0ba9fbfa01b5270c96627c4ef784da859931e02f04419c829e83484087c34e79"),
}
SAME = 0.42  # somiglianza (coseno) oltre cui due impronte sono la stessa persona; SFace indica 0.363 come minimo
SURE = 0.55  # oltre questa la foto è abbastanza certa da diventare un nuovo esempio di quella persona
MIN_FACE = 48  # lato minimo in pixel: sotto, l'impronta non è affidabile


@dataclass
class Face:
    embedding: np.ndarray | None  # None se il viso è troppo piccolo per riconoscerlo
    score: float
    size: int
    crop: bytes  # JPEG quadrato attorno al viso, per lo schermo


class Faces:
    def __init__(self, data_dir: str) -> None:
        self.dir = Path(data_dir) / "models" / "faces"
        self._lock = threading.Lock()
        self._det = self._rec = self._cv = None

    def _load(self) -> None:
        if self._det is not None:
            return
        import cv2

        self.dir.mkdir(parents=True, exist_ok=True)
        for name, (folder, digest) in MODELS.items():
            path = self.dir / name
            if not path.exists():
                log.info("scarico il modello %s", name)
                with urllib.request.urlopen(ZOO + folder + name, timeout=120, context=net._SSL) as resp:
                    data = resp.read()
                if hashlib.sha256(data).hexdigest() != digest:
                    raise RuntimeError(f"{name}: il file scaricato non è quello atteso")
                path.write_bytes(data)
        self._cv = cv2
        self._det = cv2.FaceDetectorYN.create(str(self.dir / "face_detection_yunet_2023mar.onnx"), "", (320, 320), 0.75, 0.3, 20)
        self._rec = cv2.FaceRecognizerSF.create(str(self.dir / "face_recognition_sface_2021dec.onnx"), "")

    def _jpeg(self, img: np.ndarray, side: int = 720) -> bytes:
        cv2 = self._cv
        h, w = img.shape[:2]
        if max(h, w) > side:
            k = side / max(h, w)
            img = cv2.resize(img, (round(w * k), round(h * k)), interpolation=cv2.INTER_AREA)
        return cv2.imencode(".jpg", img, [cv2.IMWRITE_JPEG_QUALITY, 86])[1].tobytes()

    def small(self, jpeg: bytes, side: int = 1280) -> bytes:
        """La stessa foto, rimpicciolita: per mandarla a descrivere senza sprecare."""
        with self._lock:
            self._load()
            img = self._cv.imdecode(np.frombuffer(jpeg, np.uint8), self._cv.IMREAD_COLOR)
            return jpeg if img is None else self._jpeg(img, side)

    def square(self, jpeg: bytes) -> bytes:
        """La foto intera ritagliata a quadrato al centro: per quando non si vede nessun viso."""
        with self._lock:
            self._load()
            img = self._cv.imdecode(np.frombuffer(jpeg, np.uint8), self._cv.IMREAD_COLOR)
            if img is None:
                return jpeg
            h, w = img.shape[:2]
            s = min(h, w)
            return self._jpeg(img[(h - s) // 2 : (h - s) // 2 + s, (w - s) // 2 : (w - s) // 2 + s])

    def find(self, jpeg: bytes) -> list[Face]:
        """I visi nella foto, dal più grande al più piccolo."""
        with self._lock:
            self._load()
            cv2 = self._cv
            img = cv2.imdecode(np.frombuffer(jpeg, np.uint8), cv2.IMREAD_COLOR)
            if img is None:
                return []
            h, w = img.shape[:2]
            if max(h, w) > 1600:  # oltre non serve e rallenta
                k = 1600 / max(h, w)
                img = cv2.resize(img, (round(w * k), round(h * k)), interpolation=cv2.INTER_AREA)
                h, w = img.shape[:2]
            self._det.setInputSize((w, h))
            _, found = self._det.detect(img)
            out = []
            for row in found if found is not None else []:
                x, y, fw, fh = (float(v) for v in row[:4])
                size = int(min(fw, fh))
                emb = None
                if size >= MIN_FACE:
                    vec = self._rec.feature(self._rec.alignCrop(img, row)).flatten().astype(np.float32)
                    emb = vec / (np.linalg.norm(vec) + 1e-9)
                # Ritaglio quadrato largo: viso, capelli, spalle.
                side = int(min(max(fw, fh) * 2.6, min(h, w)))
                cx, cy = x + fw / 2, y + fh / 2 + fh * 0.15
                x0 = int(min(max(cx - side / 2, 0), w - side))
                y0 = int(min(max(cy - side / 2, 0), h - side))
                out.append(Face(emb, float(row[14]), size, self._jpeg(img[y0 : y0 + side, x0 : x0 + side])))
            return sorted(out, key=lambda f: -f.size)
