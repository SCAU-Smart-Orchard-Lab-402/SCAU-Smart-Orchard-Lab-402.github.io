import os
import re
from pathlib import Path
from urllib.parse import urlsplit

from fastapi import FastAPI, Request
from fastapi.exceptions import RequestValidationError
from fastapi.responses import FileResponse, JSONResponse, Response
from fastapi.staticfiles import StaticFiles
from starlette.middleware.trustedhost import TrustedHostMiddleware

from . import __version__
from .autolabel import AutoLabel, Decision, Rule, RunRequest
from .jobs import Jobs
from .lerobot_export import export_lerobot
from .mcap_import import import_recording
from .media import prepare_preview
from .projects import Projects
from .schema import Annotation, ImportRequest, LeRobotExportRequest, RegisterRequest, WindowRequest
from .service import Service
from .storage import ConflictError, locked
from .task_export import clean, export_snapshot, export_task
from .task_schema import (
    BindRequest,
    CleanRequest,
    ProjectCreate,
    ProjectUpdate,
    TaskAnnotation,
    TaskExportRequest,
)


def create_app(storage: Path | None = None) -> FastAPI:
    service = Service(storage or Path(os.environ.get("DATECOLLECT_HOME", "工作数据")))
    app = FastAPI(title="SCAU-具身智能数据采集平台", version=__version__)
    app.state.service = service
    jobs = Jobs(service.storage / "后台任务")
    app.state.jobs = jobs
    projects = Projects(service)
    app.state.projects = projects
    autolabel = AutoLabel(projects)
    app.state.autolabel = autolabel
    app.add_middleware(TrustedHostMiddleware, allowed_hosts=["127.0.0.1", "localhost", "[::1]"])

    @app.middleware("http")
    async def local_origin(request: Request, call_next):
        origin = request.headers.get("origin")
        if origin and urlsplit(origin).netloc != request.headers.get("host"):
            return JSONResponse({"detail": "仅允许本机同源访问"}, status_code=403)
        if request.headers.get("sec-fetch-site") == "cross-site":
            return JSONResponse({"detail": "禁止跨站访问本地文件服务"}, status_code=403)
        response = await call_next(request)
        response.headers["X-Content-Type-Options"] = "nosniff"
        response.headers["Referrer-Policy"] = "no-referrer"
        response.headers.setdefault("Cache-Control", "no-store")
        response.headers["Content-Security-Policy"] = (
            "default-src 'self'; script-src 'self'; style-src 'self' 'unsafe-inline'; "
            "img-src 'self' blob:; media-src 'self' blob:; connect-src 'self'; frame-ancestors 'none'; base-uri 'self'"
        )
        return response

    @app.exception_handler(ConflictError)
    async def conflict(_request, exc):
        return JSONResponse({"detail": str(exc)}, status_code=409)

    @app.exception_handler(ValueError)
    async def invalid(_request, exc):
        return JSONResponse({"detail": str(exc)}, status_code=400)

    @app.exception_handler(OSError)
    async def inaccessible(_request, exc):
        return JSONResponse({"detail": f"文件读取/写入失败：{exc}"}, status_code=400)

    @app.exception_handler(RequestValidationError)
    async def validation(_request, exc):
        message = "; ".join(f"{'.'.join(map(str, item['loc']))}: {item['msg']}" for item in exc.errors())
        return JSONResponse({"detail": message}, status_code=422)

    @app.get("/api/health")
    def health():
        return {"status": "ok", "version": __version__, "storage": str(service.storage)}

    @app.get("/api/datasets")
    def datasets():
        return service.records()

    @app.get("/api/recordings")
    def recordings():
        rows = []
        for record in service.records():
            dataset = service.dataset(record["id"], fresh=True)
            for episode, meta in sorted(dataset.episodes.items()):
                annotation = service.load_annotation(record["id"], episode)
                rows.append({"dataset_id": record["id"], "episode_index": episode,
                             "name": record["name"] + (f" · 录像{episode + 1}" if len(dataset.episodes) > 1 else ""),
                             "length": int(meta["length"]), "fps": dataset.fps,
                             "annotation_count": len(annotation["intervals"]), "revision": annotation["revision"],
                             "prompt": annotation["prompt_override"] or " / ".join(meta.get("tasks", []))})
        return rows

    @app.post("/api/imports")
    def import_mcap(body: ImportRequest):
        return jobs.submit(lambda progress: import_recording(service, body.source, body.name, body.prompt, progress))

    @app.get("/api/jobs/{job_id}")
    def job_status(job_id: str):
        return jobs.get(job_id)

    @app.post("/api/datasets/{dataset_id}/episodes/{episode}/preview")
    def preview(dataset_id: str, episode: int):
        dataset = service.dataset(dataset_id, fresh=True)
        dataset.episode(episode)
        return jobs.submit(lambda progress: prepare_preview(service, dataset_id, episode, progress),
                           key=(dataset_id, dataset.signature, episode))

    @app.get("/api/media/{dataset_id}/{signature}/{episode}/{camera}")
    def media(dataset_id: str, signature: str, episode: int, camera: int):
        service.record(dataset_id)
        if not re.fullmatch(r"[a-f0-9]{64}", signature) or episode < 0 or camera < 0:
            raise ValueError("无效视频路径")
        path = service.storage / "播放缓存" / dataset_id / signature / str(episode) / f"{camera}.mp4"
        if not path.is_file():
            raise ValueError("预览视频尚未准备好")
        return FileResponse(path, media_type="video/mp4", headers={"Cache-Control": "private, max-age=86400"})

    @app.post("/api/lerobot-exports")
    def batch_export(body: LeRobotExportRequest):
        for recording in body.recordings:
            service.dataset(recording.dataset_id).episode(recording.episode_index)
        return jobs.submit(lambda progress: export_lerobot(service, body.name, body.recordings, progress))

    @app.get("/api/lerobot-exports/{export_id}/download")
    def batch_download(export_id: str):
        if not re.fullmatch(r"[a-f0-9]{32}", export_id):
            raise ValueError("无效导出ID")
        folder = service.storage / "LeRobot导出" / export_id
        if not (folder / "完成.json").is_file():
            raise ValueError("LeRobot尚未生成完成")
        return FileResponse(folder / "dataset.zip", media_type="application/zip", filename="datecollect_lerobot.zip")

    @app.post("/api/datasets")
    def register(body: RegisterRequest):
        return service.register(body)

    @app.get("/api/datasets/{dataset_id}")
    def dataset_summary(dataset_id: str):
        return {**service.record(dataset_id), **service.dataset(dataset_id, fresh=True).summary()}

    @app.get("/api/datasets/{dataset_id}/episodes/{episode}/annotations")
    def annotation(dataset_id: str, episode: int):
        service.dataset(dataset_id, fresh=True)
        return service.load_annotation(dataset_id, episode)

    @app.put("/api/datasets/{dataset_id}/episodes/{episode}/annotations")
    def save_annotation(dataset_id: str, episode: int, body: Annotation):
        return service.save_annotation(dataset_id, episode, body)

    @app.get("/api/datasets/{dataset_id}/episodes/{episode}/frame")
    def frame(dataset_id: str, episode: int, frame: int, camera: str):
        return Response(service.dataset(dataset_id).frame_jpeg(episode, frame, camera), media_type="image/jpeg")

    @app.get("/api/datasets/{dataset_id}/episodes/{episode}/sample")
    def sample(dataset_id: str, episode: int, frame: int):
        return service.dataset(dataset_id).sample(episode, frame)

    @app.post("/api/datasets/{dataset_id}/windows")
    def windows(dataset_id: str, body: WindowRequest):
        service.record(dataset_id)
        with locked(service.storage / "标注" / dataset_id / ".lock"):
            return service.window_plan(dataset_id, body)[0]

    @app.post("/api/datasets/{dataset_id}/exports")
    def export(dataset_id: str, body: WindowRequest):
        return service.export(dataset_id, body)

    @app.get("/api/exports/{export_id}/{kind}")
    def download(export_id: str, kind: str):
        if not re.fullmatch(r"[a-f0-9]{32}", export_id) or kind not in ("manifest", "csv"):
            raise ValueError("导出 ID 或文件类型不正确")
        name = "训练窗口.json" if kind == "manifest" else "训练窗口.csv"
        path = service.storage / "训练清单" / export_id / name
        if not path.is_file():
            raise ValueError("导出文件不存在")
        return FileResponse(path, filename=name)

    @app.get("/api/projects")
    def project_list():
        return projects.list()

    @app.post("/api/projects")
    def project_create(body: ProjectCreate):
        return projects.create(body)

    @app.get("/api/projects/{project_id}")
    def project_get(project_id: str):
        return projects.get(project_id)

    @app.put("/api/projects/{project_id}")
    def project_update(project_id: str, body: ProjectUpdate):
        return projects.update(project_id, body)

    @app.get("/api/projects/{project_id}/recordings")
    def project_recordings(project_id: str):
        return projects.recordings(project_id)

    @app.post("/api/projects/{project_id}/recordings")
    def project_bind(project_id: str, body: BindRequest):
        return projects.bind(project_id, body.recordings, body.revision)

    @app.post("/api/projects/{project_id}/imports")
    def project_import(project_id: str, body: ImportRequest):
        projects.get(project_id)

        def work(progress):
            result = import_recording(service, body.source, body.name, body.prompt, progress)
            projects.bind(project_id, [result])  # Latest revision checked inside the project lock.
            return {**result, "project_id": project_id}

        return jobs.submit(work)

    @app.get("/api/projects/{project_id}/datasets/{dataset_id}/episodes/{episode}/annotations")
    def task_annotation(project_id: str, dataset_id: str, episode: int):
        with projects.lock(project_id):
            return projects.load_annotation(project_id, dataset_id, episode)

    @app.put("/api/projects/{project_id}/datasets/{dataset_id}/episodes/{episode}/annotations")
    def task_save_annotation(project_id: str, dataset_id: str, episode: int, body: TaskAnnotation):
        return projects.save_annotation(project_id, dataset_id, episode, body)

    @app.post("/api/projects/{project_id}/clean")
    def task_clean(project_id: str, body: CleanRequest):
        projects.selection(projects.get(project_id), body.recordings)
        return jobs.submit(lambda progress: clean(projects, project_id, body, progress))

    @app.get("/api/projects/{project_id}/reports/{report_id}")
    def task_report(project_id: str, report_id: str):
        return projects.report(project_id, report_id)

    @app.post("/api/projects/{project_id}/exports")
    def task_export(project_id: str, body: TaskExportRequest):
        with projects.lock(project_id):
            export_snapshot(projects, project_id, body)
        return jobs.submit(lambda progress: export_task(projects, project_id, body, progress))

    @app.get("/api/projects/{project_id}/autolabel")
    def autolabel_status(project_id: str):
        return autolabel.status(project_id)

    @app.put("/api/projects/{project_id}/autolabel")
    def autolabel_save(project_id: str, body: Rule):
        return autolabel.save_rule(project_id, body)

    @app.post("/api/projects/{project_id}/autolabel/exam")
    def autolabel_exam(project_id: str):
        rule = autolabel.rule(project_id)
        autolabel.script_path(rule["script"])
        if not rule["demos"]:
            raise ValueError("请先设置至少一条示范录像")
        return jobs.submit(lambda progress: autolabel.exam(project_id, progress))

    @app.post("/api/projects/{project_id}/autolabel/run")
    def autolabel_run(project_id: str, body: RunRequest):
        project = projects.get(project_id)
        projects.selection(project, body.recordings)
        with projects.lock(project_id):
            exam, why = autolabel.ready(project_id, project, autolabel.rule(project_id))
        if not exam:
            raise ValueError(why)
        return jobs.submit(lambda progress: autolabel.run(project_id, body.recordings, progress))

    @app.get("/api/projects/{project_id}/autolabel/sheets/{dataset_id}/{episode}")
    def autolabel_sheet(project_id: str, dataset_id: str, episode: int):
        projects.selection(projects.get(project_id), [{"dataset_id": dataset_id, "episode_index": episode}])
        path = autolabel.sheet_path(project_id, dataset_id, episode)
        if not path.is_file():
            raise ValueError("核对图不存在")
        return FileResponse(path, media_type="image/jpeg")

    @app.post("/api/projects/{project_id}/autolabel/decisions")
    def autolabel_decide(project_id: str, body: Decision):
        return autolabel.decide(project_id, body)

    app.mount("/static", StaticFiles(directory=Path(__file__).parent / "static"), name="assets")
    app.mount("/", StaticFiles(directory=Path(__file__).parent / "static", html=True), name="ui")
    return app
