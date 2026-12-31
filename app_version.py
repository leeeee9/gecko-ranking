"""
앱 버전 안내 API — 밀웜마켓 · 게코디펜스 공용 업데이트 팝업 (Render `gecko-ranking`).

GET /api/app-version?app=mealworm|gecko

응답 (200):
    {
      "ok": true,
      "app": "mealworm",
      "latest_version_code": 22,
      "latest_version_name": "2.2.5",
      "min_supported_version_code": 1,
      "force_update": false,
      "title": "새 버전이 나왔어요!",
      "message": "더 안정적이고 편해진 최신 버전으로 업데이트해 주세요.",
      "store_url": "https://play.google.com/store/apps/details?id=com.feedingncare.geckomorph"
    }

- 모르는 app(또는 app 누락) → 400 {"ok": false, "error": "unknown_app" | "missing_app"}.
- DB·기존 엔드포인트·기존 테이블은 전혀 건드리지 않는다 (읽기 전용·무상태).
- 값은 환경변수로 배포 없이 즉시 조정한다(Render Environment):
    MEALWORM_LATEST_CODE / MEALWORM_LATEST_NAME / MEALWORM_MIN_CODE /
    MEALWORM_FORCE_UPDATE / MEALWORM_UPDATE_MSG / (선택) MEALWORM_UPDATE_TITLE
    GECKO_LATEST_CODE / GECKO_LATEST_NAME / GECKO_MIN_CODE /
    GECKO_FORCE_UPDATE / GECKO_UPDATE_MSG / (선택) GECKO_UPDATE_TITLE
  기본값은 현재 게시된 실측 버전 — mealworm 22 / 2.2.5, gecko 2 / 2.1.
- force_update 는 "1/true/yes/on" 이 참, "0/false/no/off" 가 거짓. 잘못된 값은 기본값으로 떨어진다.
- min_supported_version_code 는 latest_version_code 보다 클 수 없다(설정 실수 보정).
"""
import os

from flask import Blueprint, jsonify, request

app_version_bp = Blueprint("app_version", __name__)

DEFAULT_TITLE = "새 버전이 나왔어요!"
DEFAULT_MESSAGE = "더 안정적이고 편해진 최신 버전으로 업데이트해 주세요."

APPS = {
    "mealworm": {
        "store_url": "https://play.google.com/store/apps/details?id=com.feedingncare.geckomorph",
        "env_prefix": "MEALWORM",
        "latest_version_code": 22,
        "latest_version_name": "2.2.5",
        "min_supported_version_code": 1,
        "force_update": False,
    },
    "gecko": {
        "store_url": "https://play.google.com/store/apps/details?id=com.feedingncare.geckodefense",
        "env_prefix": "GECKO",
        "latest_version_code": 2,
        "latest_version_name": "2.1",
        "min_supported_version_code": 1,
        "force_update": False,
    },
}

TRUE_WORDS = ("1", "true", "yes", "y", "on")
FALSE_WORDS = ("0", "false", "no", "n", "off")


def _env_int(name, default, minimum=None):
    raw = (os.environ.get(name) or "").strip()
    if not raw:
        return default
    try:
        value = int(raw)
    except (TypeError, ValueError):
        return default
    if minimum is not None:
        value = max(minimum, value)
    return value


def _env_bool(name, default):
    raw = (os.environ.get(name) or "").strip().lower()
    if raw in TRUE_WORDS:
        return True
    if raw in FALSE_WORDS:
        return False
    return default


def _env_str(name, default):
    raw = os.environ.get(name)
    if raw is None:
        return default
    text = raw.strip()
    return text if text else default


def app_version_config(app_key):
    """app_key(mealworm|gecko)의 현재 업데이트 안내 값을 환경변수에서 읽어 만든다."""
    spec = APPS[app_key]
    prefix = spec["env_prefix"]
    latest_code = _env_int(f"{prefix}_LATEST_CODE", spec["latest_version_code"], minimum=1)
    latest_name = _env_str(f"{prefix}_LATEST_NAME", spec["latest_version_name"])
    min_code = _env_int(f"{prefix}_MIN_CODE", spec["min_supported_version_code"], minimum=1)
    if min_code > latest_code:
        min_code = latest_code
    force = _env_bool(f"{prefix}_FORCE_UPDATE", spec["force_update"])
    return {
        "latest_version_code": latest_code,
        "latest_version_name": latest_name,
        "min_supported_version_code": min_code,
        "force_update": force,
        "title": _env_str(f"{prefix}_UPDATE_TITLE", DEFAULT_TITLE),
        "message": _env_str(f"{prefix}_UPDATE_MSG", DEFAULT_MESSAGE),
        "store_url": spec["store_url"],
    }


@app_version_bp.get("/api/app-version")
def get_app_version():
    raw = request.args.get("app")
    key = (raw or "").strip().lower()
    if not key:
        return jsonify(ok=False, error="missing_app", allowed=sorted(APPS.keys())), 400
    if key not in APPS:
        return jsonify(ok=False, error="unknown_app", allowed=sorted(APPS.keys())), 400
    payload = {"ok": True, "app": key}
    payload.update(app_version_config(key))
    return jsonify(payload)
