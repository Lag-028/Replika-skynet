"""FastAPI: вход, загрузка звонков, разбор и обратная связь."""

from contextlib import asynccontextmanager
from datetime import datetime
from hmac import compare_digest
import logging
from secrets import token_hex
from typing import Annotated, Literal
from zoneinfo import ZoneInfo

from fastapi import BackgroundTasks, Depends, FastAPI, Form, HTTPException, Request, UploadFile
from fastapi.responses import FileResponse, JSONResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, Field, field_validator
from starlette.middleware.sessions import SessionMiddleware

import demo
from analyze import AnalyzeError, analyze
from rules import CRITERION_STATUSES, DIRECTIONS, FOLLOWUP_STATUSES, GOALS
from settings import OPERATORS, ROOT, Settings
from store import Conflict, Missing, Store, iso, new_id
from transcripts import GIGAAM_MODEL, MAX_UPLOAD_BYTES, TranscriptError, parse, probe_audio, transcribe_audio

log = logging.getLogger(__name__)

Channel = Literal["left", "right", "unknown", "operator", "client"]
Length = Annotated[str, Field(max_length=1500)]
ADMIN = "manager"


class Login(BaseModel):
    account: str = Field(max_length=40)
    password: str = Field(default="", max_length=300)


class Note(BaseModel):
    finding: Annotated[str, Field(min_length=1, max_length=1500)]
    anchor: float | None = Field(default=None, ge=0, le=1800)
    action: Length = ""
    when: Length = ""
    success: Length = ""

    @field_validator("finding")
    @classmethod
    def nonempty(cls, value):
        if not value.strip():
            raise ValueError("Введите комментарий.")
        return value.strip()


class Decision(BaseModel):
    decision: Literal["confirmed", "edited", "rejected"]
    finding: Length | None = None
    action: Length | None = None
    when: Length | None = None
    success: Length | None = None
    critical: bool | None = None


class Publish(BaseModel):
    track_ids: list[str] = Field(default_factory=list, max_length=2)


class CriterionReview(BaseModel):
    status: str
    reason: Length
    critical: bool = False


class CheckReview(BaseModel):
    status: str
    reason: Length
    reply_ids: list[Annotated[int, Field(strict=True, gt=0)]] = Field(default_factory=list, max_length=20)


class CloseReview(BaseModel):
    reason: Length


class Process(BaseModel):
    channel: Channel | None = None
    retranscribe: bool = False


class DemoFollowup(BaseModel):
    scenario: Literal["applied", "missed", "not_applicable", "insufficient_data"]


def process_call(store, settings, call, token, channel, stage, recommendations):
    call_id = call["id"]
    replies = call["transcript"]
    try:
        if stage == "transcribing":
            if not call["audio_name"]:
                raise TranscriptError("Для распознавания нужна запись.")
            path = _audio_path(store, call["audio_name"])
            replies = transcribe_audio(path, channel, settings.asr_model, settings.asr_cache)
            source = "gigaam" if settings.asr_model == GIGAAM_MODEL else "whisper"
            if not store.set_transcript(call_id, token, replies, source):
                return
        if not settings.llm_ready:
            store.end_job(call_id, token, "transcribed")
            return
        draft = analyze(call, replies, recommendations, settings)
        store.end_job(call_id, token, "ready", draft=draft)
    except (AnalyzeError, TranscriptError) as error:
        store.end_job(call_id, token, "error", str(error))
    except Exception as error:
        log.error("Сбой обработки звонка %s (%s)", call_id, type(error).__name__)
        store.end_job(
            call_id, token, "error",
            "Ошибка обработки. Если она повторяется, проверьте доступность модели и файлов данных.",
        )


def _audio_path(store, name):
    if name.startswith("demo:"):
        return ROOT / "demo_audio" / name.removeprefix("demo:")
    return store.audio_dir / name


def create_app(settings=None):
    settings = settings or Settings.from_env()
    store = Store(settings.data_dir)

    @asynccontextmanager
    async def lifespan(app):
        store.initialize(settings.demo)
        store.recover_jobs()
        if settings.demo and settings.seed_demo:
            demo.seed(store)
        yield

    app = FastAPI(title="SkyNet Signal", lifespan=lifespan, docs_url=None,
                  redoc_url=None, openapi_url=None)
    app.state.store = store
    app.add_middleware(
        SessionMiddleware, secret_key=settings.session_secret or token_hex(32),
        session_cookie="skynet_signal", same_site="strict", https_only=settings.secure_cookie,
        max_age=8 * 60 * 60,
    )
    app.mount("/static", StaticFiles(directory=ROOT / "static"), name="static")

    @app.exception_handler(Missing)
    async def missing_handler(request, error):
        return JSONResponse({"detail": str(error)}, status_code=404)

    @app.exception_handler(Conflict)
    @app.exception_handler(TranscriptError)
    async def conflict_handler(request, error):
        return JSONResponse({"detail": str(error)}, status_code=422)

    @app.middleware("http")
    async def prevent_cache(request, call_next):
        response = await call_next(request)
        if request.url.path.startswith("/api/"):
            response.headers["Cache-Control"] = "no-store, private"
        elif request.url.path.startswith("/static/"):
            response.headers["Cache-Control"] = "no-cache"
        response.headers["X-Content-Type-Options"] = "nosniff"
        response.headers["Referrer-Policy"] = "same-origin"
        return response

    def actor(request):
        account = request.session.get("account")
        allowed = OPERATORS if settings.demo else settings.operator_passwords
        if account == ADMIN or account in allowed:
            return account
        return None

    def authenticated(request: Request):
        account = actor(request)
        if account is None:
            raise HTTPException(401, "Войдите в систему.")
        return account

    def manager(account: Annotated[str, Depends(authenticated)]):
        if account != ADMIN:
            raise HTTPException(403, "Действие доступно руководителю.")
        return account

    Auth = Annotated[str, Depends(authenticated)]
    Manager = Annotated[str, Depends(manager)]

    def session_info(account):
        info = {
            "demo": settings.demo, "account": account,
            "role": None if account is None else "manager" if account == ADMIN else "operator",
        }
        if settings.demo or account is None or account == ADMIN:
            info["operators"] = store.operators()
        if account and account != ADMIN:
            info["name"] = OPERATORS[account]
        if account == ADMIN:
            info["llm_ready"] = settings.llm_ready
        return info

    @app.get("/")
    def home():
        return FileResponse(ROOT / "static" / "index.html", headers={"Cache-Control": "no-cache"})

    @app.get("/api/session")
    def session(request: Request):
        account = actor(request)
        if account is None and settings.demo:
            account = ADMIN
            request.session["account"] = account
        return session_info(account)

    @app.post("/api/session")
    def login(request: Request, body: Login):
        account = body.account
        password = settings.manager_password if account == ADMIN else settings.operator_passwords.get(account, "")
        valid_demo = settings.demo and (account == ADMIN or account in OPERATORS)
        if not valid_demo and (not password or not compare_digest(password.encode(), body.password.encode())):
            raise HTTPException(401, "Проверьте учётную запись и пароль.")
        request.session.clear()
        request.session["account"] = account
        return session_info(account)

    @app.delete("/api/session")
    def logout(request: Request):
        request.session.clear()
        return session_info(None)

    @app.get("/api/calls")
    def calls(account: Auth):
        return store.call_list(account == ADMIN, None if account == ADMIN else account)

    @app.get("/api/calls/{call_id}")
    def call_detail(call_id: str, account: Auth):
        return store.detail(call_id, account == ADMIN, None if account == ADMIN else account)

    @app.get("/api/calls/{call_id}/audio")
    def call_audio(call_id: str, account: Auth):
        name = store.audio(call_id, None if account == ADMIN else account)
        if not name:
            raise Missing("У звонка нет аудиозаписи.")
        path = _audio_path(store, name)
        if not path.is_file():
            raise Missing("Файл записи не найден.")
        return FileResponse(path, media_type="audio/mpeg")

    @app.post("/api/calls", status_code=201)
    def create_call(
        _: Manager, tasks: BackgroundTasks,
        operator_id: Annotated[str, Form()], title: Annotated[str, Form()],
        started_at: Annotated[str, Form()], direction: Annotated[str, Form()],
        goal: Annotated[str, Form()], channel: Annotated[Channel, Form()] = "right",
        transcript: Annotated[str, Form()] = "", audio: UploadFile | None = None,
    ):
        title = title.strip()
        if not title or len(title) > 140 or operator_id not in OPERATORS:
            raise TranscriptError("Укажите название звонка до 140 символов и оператора.")
        if direction not in DIRECTIONS or goal not in GOALS:
            raise TranscriptError("Укажите направление и цель звонка.")
        try:
            date = datetime.fromisoformat(started_at)
            if date.tzinfo is None:
                date = date.replace(tzinfo=ZoneInfo("Europe/Moscow"))
            timestamp = iso(date)
        except (ValueError, OverflowError):
            raise TranscriptError("Укажите дату и время начала звонка.") from None
        replies = parse(transcript) if transcript.strip() else []
        if not replies and not audio:
            raise TranscriptError("Добавьте MP3 или расшифровку.")
        call_id = new_id()
        call = {
            "id": call_id, "title": title, "operator_id": operator_id, "started_at": timestamp,
            "direction": direction, "goal": goal, "channel": channel,
        }
        if audio:
            path = store.audio_dir / f"{call_id}.mp3"
            try:
                with path.open("xb") as stream:
                    size = 0
                    while chunk := audio.file.read(1024 * 1024):
                        size += len(chunk)
                        if size > MAX_UPLOAD_BYTES:
                            raise TranscriptError("Размер MP3 не должен превышать 70 МБ.")
                        stream.write(chunk)
                duration, _ = probe_audio(path)
                if any((reply["end"] or reply["start"] or 0) > duration + 0.1 for reply in replies):
                    raise TranscriptError("Таймкод расшифровки выходит за пределы записи.")
                call.update(audio_name=path.name, duration=duration)
                store.insert_call(call, replies)
            except Exception:
                path.unlink(missing_ok=True)
                raise
        else:
            store.insert_call(call, replies)
        if not replies or settings.llm_ready:
            tasks.add_task(process_call, store, settings, *store.begin_job(call_id))
        return {"id": call_id}

    @app.post("/api/calls/{call_id}/process", status_code=202)
    def start_processing(call_id: str, body: Process, _: Manager, tasks: BackgroundTasks):
        call = store.detail(call_id, True)
        if call["source"] == "demo":
            raise Conflict("Для учебного звонка уже подготовлен разбор.")
        if call["transcript"] and not body.retranscribe and not settings.llm_ready:
            raise Conflict("Укажите LLM_API_KEY и OPENAI_PROJECT_ID или LLM_MODEL в .env.")
        job = store.begin_job(call_id, body.channel, body.retranscribe)
        tasks.add_task(process_call, store, settings, *job)
        return {"id": call_id}

    @app.post("/api/calls/{call_id}/notes", status_code=201)
    def add_note(call_id: str, body: Note, _: Manager):
        note_id = store.add_note(
            call_id, body.finding, body.anchor, body.action.strip(), body.when.strip(),
            body.success.strip(),
        )
        return {"id": note_id}

    @app.patch("/api/calls/{call_id}/remarks/{remark_id}")
    def decide(call_id: str, remark_id: str, body: Decision, _: Manager):
        fields = body.model_dump(exclude_none=True, exclude={"decision"})
        fields = {key: value.strip() if isinstance(value, str) else value
                  for key, value in fields.items()}
        if body.decision == "edited" and not fields.get("finding"):
            raise Conflict("Введите уточнённое замечание.")
        store.update_remark(call_id, remark_id, body.decision, fields)
        return {"updated": True}

    @app.post("/api/calls/{call_id}/publish")
    def publish(call_id: str, body: Publish, _: Manager):
        return store.publish(call_id, body.track_ids)

    @app.patch("/api/calls/{call_id}/criteria/{criterion_id}")
    def update_criterion(call_id: str, criterion_id: str, body: CriterionReview, _: Manager):
        if body.status not in CRITERION_STATUSES or not body.reason.strip():
            raise Conflict("Укажите статус и основание решения по пункту.")
        store.set_criterion(call_id, criterion_id, body.status, body.reason.strip(), body.critical)
        return {"updated": True}

    @app.post("/api/calls/{call_id}/review")
    def finish_review(call_id: str, _: Manager):
        store.finish_review(call_id)
        return {"updated": True}

    @app.get("/api/recommendations")
    def recommendations(account: Auth):
        rows = store.recommendations(account == ADMIN, None if account == ADMIN else account)
        if account == ADMIN and settings.demo:
            for rec in rows:
                rec["demo_scenarios"] = demo.has_demo_scenarios(rec)
        return rows

    @app.post("/api/recommendations/{rec_id}/open")
    def open_recommendation(rec_id: str, account: Auth):
        if account == ADMIN:
            raise HTTPException(403, "Рекомендацию открывает оператор.")
        store.open_recommendation(rec_id, account)
        return {"opened": True}

    @app.post("/api/recommendations/{rec_id}/close")
    def close_recommendation(rec_id: str, body: CloseReview, _: Manager):
        if not body.reason.strip():
            raise Conflict("Укажите, почему закрываете рекомендацию.")
        store.close_recommendation(rec_id, body.reason.strip())
        return {"closed": True}

    @app.patch("/api/recommendations/{rec_id}/checks/{call_id}")
    def override_check(rec_id: str, call_id: str, body: CheckReview, _: Manager):
        if (body.status not in FOLLOWUP_STATUSES or not body.reason.strip()
                or (body.status in ("applied", "missed") and not body.reply_ids)):
            raise Conflict("Укажите решение и основание. Если возможность была, выберите фрагменты разговора.")
        store.override_check(rec_id, call_id, body.status, body.reason.strip(), sorted(set(body.reply_ids)))
        return {"updated": True}

    @app.post("/api/recommendations/{rec_id}/demo-call", status_code=201)
    def add_demo_call(rec_id: str, body: DemoFollowup, _: Manager):
        if not settings.demo:
            raise Missing("Учебный сценарий недоступен.")
        return {"id": demo.add_followup(store, rec_id, body.scenario)}

    return app


app = create_app()
