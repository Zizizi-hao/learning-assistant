from dataclasses import dataclass
import os
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[2]
HOST = "127.0.0.1"
PORT = 8765
ORIGIN = f"http://{HOST}:{PORT}"
API_PREFIX = "/api/v1"

MODEL_REPO = "mobiuslabsgmbh/faster-whisper-large-v3-turbo"
MODEL_REVISION = "0a363e9161cbc7ed1431c9597a8ceaf0c4f78fcf"
MODEL_FILES = ("config.json", "model.bin", "tokenizer.json", "vocabulary.json", "preprocessor_config.json")
MODEL_MEL_BINS = 128
MODEL_WEIGHTS_SHA256 = "e76620f83d5f5b69efd3d87e3dc180c1bd21df9fbebacfd4335e5e1efcc018da"
ASR_DEVICE = "cuda"
ASR_COMPUTE_TYPE = "float16"
SAMPLE_RATE = 16_000
FRAME_MS = 20
FRAME_SAMPLES = SAMPLE_RATE * FRAME_MS // 1000
ALIGN_WAIT_MS = 100
SOURCE_BUFFER_MS = 2000
VAD_MODE = 2
VAD_START_FRAMES = 3
VAD_PREROLL_MS = 200
VAD_SILENCE_MS = 500
VAD_MAX_SPEECH_MS = 8000
ASR_OVERLAP_MS = 300
ASR_PREVIEW_MS = 1500
ASR_OVERLOAD_MS = 30_000

WINDOW_BEFORE_MS = 30_000
WINDOW_AFTER_MS = 15_000
WINDOW_MAX_MS = 120_000
SELECT_TIMEOUT_S = 60
FINALIZE_TIMEOUT_S = 180
AGENT_PROBE_TIMEOUT_S = 3
SCREENSHOT_TIMEOUT_MS = 90_000
SYNTHESIS_TIMEOUT_MS = 60_000
MATERIAL_LIMIT = 24_000
IDEMPOTENCY_TTL_S = 24 * 60 * 60
CLOCK_INTERVAL_S = 5


@dataclass(frozen=True, slots=True)
class Settings:
    data_dir: Path
    model_path: Path
    cuda_dll_dirs: tuple[Path, ...] = ()
    frontend_dist: Path = REPO_ROOT / "frontend" / "dist"

    @classmethod
    def from_env(cls) -> "Settings":
        local = Path(os.environ.get("LOCALAPPDATA") or Path.home() / "AppData" / "Local")
        data_dir = (local / "MultimodalLearningAssistant").resolve()
        model_override = os.environ.get("MLA_MODEL_PATH")
        model_path = (
            Path(model_override).expanduser().resolve()
            if model_override
            else data_dir / "models" / "faster-whisper-large-v3-turbo" / MODEL_REVISION
        )
        single_dir = os.environ.get("MLA_CUDA_DLL_DIR", "")
        path_list = os.environ.get("MLA_CUDA_DLL_DIRS", "")
        directories = (
            Path(path.strip()).expanduser().resolve()
            for path in [single_dir, *path_list.split(os.pathsep)]
            if path.strip()
        )
        return cls(data_dir, model_path, tuple(dict.fromkeys(directories)))

    @property
    def database(self) -> Path:
        return self.data_dir / "state.sqlite3"

    @property
    def sessions_dir(self) -> Path:
        return self.data_dir / "sessions"
