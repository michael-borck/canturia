"""Song-engine selection against a gateway and a bare ACE-Step server."""

from __future__ import annotations

import json
import re
import time
from pathlib import Path
from typing import Any

import pytest
from fastapi.testclient import TestClient
from rich.console import Console
from typer.testing import CliRunner

from canturia.cli import app as cli_app
from canturia.config import load_config, resolve_settings
from canturia.core import SLOW_ENGINE_TIMEOUT, generate, save_song
from canturia.library import list_songs
from canturia.lyricists import LyricResult
from canturia.providers import AceStepError, OllamaClient
from canturia.providers.acestep import AceStepClient
from canturia.serve import create_app


def entry(
    engine_id: str, label: str, *, off: tuple[str, ...] = (), **extra: Any
) -> dict[str, Any]:
    """One Batuta engine; ``off`` names the capabilities it lacks."""
    names = (
        "duration", "seed", "sample_query", "instrumental", "lyrics", "thinking"
    )
    return {
        "id": engine_id,
        "object": "model",
        "owned_by": "batuta",
        "label": label,
        "capabilities": {name: name not in off for name in names},
        **extra,
    }


# The shape of a live /v1/models answer (2026-12-17).
DIT = {"id": "acestep/acestep-v15-turbo", "engine": "acestep"}
BARE = {"object": "list", "data": [DIT]}
SINGS_FREELY = ("duration", "sample_query", "instrumental", "thinking")
PLAYS_ONLY = ("sample_query", "lyrics", "thinking")
POWERED_BY = "Powered by Stability AI"
GATEWAY = {
    "object": "list",
    "default": "acestep",
    "data": [
        entry("acestep", "ACE-Step 1.5", licence="MIT", notes="Fastest."),
        entry(
            "yue2",
            "YuE2 3B",
            off=SINGS_FREELY,
            licence="CC-BY-NC-4.0 (weights)",
            loaded=False,
            max_duration=600,
            attribution="",
            vram_gb=9.0,
            notes="Plans a score, then sings it. Length follows the lyrics.",
        ),
        entry(
            "stable-audio",
            "Stable Audio 3 Medium",
            off=PLAYS_ONLY,
            licence="Stability AI Community License (weights)",
            loaded=False,
            max_duration=380,
            attribution=POWERED_BY,
            vram_gb=7.0,
            notes="Instrumentals only.",
        ),
        DIT,
    ],
}
ENGINE_IDS = ["acestep", "yue2", "stable-audio"]


class FakeResponse:
    def __init__(
        self, payload: Any = None, *, status_code: int = 200, content: bytes = b""
    ) -> None:
        self.payload = payload
        self.status_code = status_code
        self.content = content
        self.text = json.dumps(payload)
        self.reason = "reason"

    def json(self) -> Any:
        return self.payload


def envelope(data: Any, code: int = 200, error: Any = None) -> dict[str, Any]:
    return {"data": data, "code": code, "error": error, "timestamp": 0}


class FakeServer:
    """Stands in for ``requests.Session``; answers by route."""

    def __init__(
        self,
        models: dict[str, Any],
        *,
        progress: list[str] | None = None,
        reject: str | None = None,
        made_by: str | None = None,
    ) -> None:
        self.models = models
        self.made_by = made_by
        self.progress = list(progress or [])
        self.reject = reject
        self.paths: list[str] = []
        self.submitted: list[dict[str, Any]] = []

    def request(self, method: str, url: str, **kwargs: Any) -> FakeResponse:
        path = url.removeprefix("http://ace")
        self.paths.append(path)
        if path == "/health":
            return FakeResponse(envelope({"status": "ok"}))
        if path == "/v1/models":
            if not self.models:
                return FakeResponse(envelope(None, 503, "no list"), status_code=503)
            return FakeResponse(self.models)
        if path == "/release_task":
            self.submitted.append(kwargs["json"])
            if self.reject:
                return FakeResponse(
                    envelope(None, 400, self.reject), status_code=400
                )
            return FakeResponse(envelope({"task_id": "t1"}))
        if path == "/query_result":
            item: dict[str, Any] = {"task_id": "t1", "status": 1}
            if self.progress:
                item |= {"status": 0, "progress_text": self.progress.pop(0)}
            else:
                metas: dict[str, Any] = {"duration": 74}
                if self.made_by:
                    metas["engine"] = self.made_by
                item["result"] = json.dumps([{"file": "/out/x.mp3", "metas": metas}])
            return FakeResponse(envelope([item]))
        if path == "/v1/audio":
            return FakeResponse(content=b"ID3audio")
        raise AssertionError(f"unexpected request: {path}")


def connect(
    monkeypatch: pytest.MonkeyPatch, server: FakeServer
) -> list[AceStepClient]:
    """Route every client the core builds to ``server``; return the clients."""
    clients: list[AceStepClient] = []

    def build(settings: dict[str, Any]) -> AceStepClient:
        client = AceStepClient(
            "http://ace",
            timeout=settings["timeout"],
            session=server,  # type: ignore[arg-type]
        )
        clients.append(client)
        return client

    monkeypatch.setattr("canturia.core.client_from_settings", build)
    monkeypatch.setattr("canturia.providers.acestep.time.sleep", lambda _: None)
    return clients


def settings(**overrides: Any) -> dict[str, Any]:
    return resolve_settings({"base_url": "http://ace", **overrides})


# --- /v1/models -----------------------------------------------------------


def test_gateway_models_split_into_engines_and_dits() -> None:
    client = AceStepClient(
        "http://ace", session=FakeServer(GATEWAY)  # type: ignore[arg-type]
    )
    engines = client.engines()
    assert [engine.id for engine in engines] == ENGINE_IDS
    yue = engines[1]
    assert yue.label == "YuE2 3B"
    assert yue.licence == "CC-BY-NC-4.0 (weights)"
    assert yue.vram_gb == 9.0
    assert yue.supports("seed") is True
    assert yue.supports("duration") is False
    assert yue.supports("something_new") is True
    assert engines[0].max_duration is None
    assert engines[0].attribution == ""
    assert engines[2].max_duration == 380
    assert engines[2].attribution == POWERED_BY
    assert client.models() == ["acestep-v15-turbo"]


def test_bare_server_lists_no_engines() -> None:
    client = AceStepClient(
        "http://ace", session=FakeServer(BARE)  # type: ignore[arg-type]
    )
    assert client.engines() == []
    assert client.models() == ["acestep-v15-turbo"]
    with pytest.raises(AceStepError, match="plain ACE-Step server"):
        client.engine("yue2")


# --- config ---------------------------------------------------------------


def test_engine_setting(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr("canturia.config.find_home_config", lambda: None)
    monkeypatch.setattr("canturia.config.find_project_config", lambda: None)
    monkeypatch.delenv("CANTURIA_ENGINE", raising=False)
    assert load_config()["engine"] == "acestep"
    assert settings()["engine"] == "acestep"
    assert settings(engine="yue2")["engine"] == "yue2"
    monkeypatch.setenv("CANTURIA_ENGINE", "heartmula")
    assert settings(engine="yue2")["engine"] == "heartmula"


# --- generation -----------------------------------------------------------


def test_acestep_request_is_unchanged(monkeypatch: pytest.MonkeyPatch) -> None:
    server = FakeServer(BARE)
    clients = connect(monkeypatch, server)
    generate("lyrics", "[Verse]\nhi", settings())
    body = server.submitted[0]
    assert "model" not in body
    assert body["thinking"] is True
    assert "/v1/models" not in server.paths
    assert clients[0].timeout == 900


def test_other_engine_request(monkeypatch: pytest.MonkeyPatch) -> None:
    server = FakeServer(GATEWAY)
    clients = connect(monkeypatch, server)
    # `model` in the config is an ACE-Step DiT; it must not win over the engine.
    configured = settings(engine="yue2", model="acestep-v15-turbo")
    result = generate("lyrics", "[Verse]\nhi", configured)
    body = server.submitted[0]
    assert body["model"] == "yue2"
    assert "thinking" not in body
    assert result.engine == "yue2"
    assert clients[0].timeout == SLOW_ENGINE_TIMEOUT == 3600


def test_engine_argument_wins_over_config(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    server = FakeServer(GATEWAY)
    connect(monkeypatch, server)
    generate("lyrics", "hi", settings(engine="yue2"), engine="acestep")
    assert "model" not in server.submitted[0]


@pytest.mark.parametrize(
    ("configured", "explicit", "expected"),
    [(900, None, 3600), (7200, None, 7200), (900, 120, 120)],
)
def test_slow_engine_timeout(
    monkeypatch: pytest.MonkeyPatch,
    configured: float,
    explicit: float | None,
    expected: float,
) -> None:
    clients = connect(monkeypatch, FakeServer(GATEWAY))
    generate(
        "lyrics",
        "hi",
        settings(timeout=configured),
        engine="yue2",
        timeout=explicit,
    )
    assert clients[0].timeout == expected


def test_unknown_engine_fails_before_writing_lyrics(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    server = FakeServer(GATEWAY)
    connect(monkeypatch, server)

    def no_lyrics(*args: Any, **kwargs: Any) -> LyricResult:
        raise AssertionError("lyrics were written for an unknown engine")

    monkeypatch.setattr("canturia.core.lyrics", no_lyrics)
    with pytest.raises(AceStepError, match="Available: acestep, yue2, stable-audio"):
        generate("topic", "rain", settings(), engine="yue3")
    assert server.submitted == []


def test_dit_model_conflicts_with_other_engine(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    connect(monkeypatch, FakeServer(GATEWAY))
    with pytest.raises(ValueError, match="cannot be combined"):
        generate(
            "lyrics", "hi", settings(), engine="yue2", model="acestep-v15-turbo"
        )


def test_rejection_is_shown_as_is(monkeypatch: pytest.MonkeyPatch) -> None:
    reason = "YuE2 3B cannot make instrumentals; give it lyrics."
    connect(monkeypatch, FakeServer(GATEWAY, reject=reason))
    with pytest.raises(AceStepError) as caught:
        generate("lyrics", "hi", settings(), engine="yue2", instrumental=True)
    assert str(caught.value) == reason


def test_progress_text_is_reported(monkeypatch: pytest.MonkeyPatch) -> None:
    states = ["queued (1 ahead)", "loading YuE2 3B on the RTX 4060 Ti", "nar 20/32"]
    connect(monkeypatch, FakeServer(GATEWAY, progress=states))
    seen: list[str] = []
    generate("lyrics", "hi", settings(), engine="yue2", on_progress=seen.append)
    assert seen == states


def test_saved_song_records_engine_and_real_length(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    connect(monkeypatch, FakeServer(GATEWAY))
    result = generate("lyrics", "hi", settings(), engine="yue2", duration=30)
    _, sidecar = save_song(result, result.songs[0], out_dir=tmp_path)
    assert json.loads(sidecar.read_text("utf-8"))["engine"] == "yue2"
    saved = list_songs(tmp_path)[0]
    assert saved["engine"] == "yue2"
    assert saved["duration"] == 74


def test_foreign_entries_with_capabilities_are_not_engines() -> None:
    other = {**entry("chat", "Chat"), "owned_by": "someone-else"}
    client = AceStepClient(
        "http://ace",
        session=FakeServer({"data": [other]}),  # type: ignore[arg-type]
    )
    assert client.engines() == []


@pytest.mark.parametrize(
    ("engine", "duration", "sent"),
    [
        # It chooses its own length; 45 from the config would only cut it off.
        ("yue2", None, None),
        ("yue2", 90, 90),
        ("stable-audio", None, 45),
        ("stable-audio", 90, 90),
        ("acestep", None, 45),
    ],
)
def test_length_sent(
    monkeypatch: pytest.MonkeyPatch,
    engine: str,
    duration: float | None,
    sent: float | None,
) -> None:
    server = FakeServer(GATEWAY)
    connect(monkeypatch, server)
    result = generate(
        "lyrics", "hi", settings(duration=45), engine=engine, duration=duration
    )
    assert server.submitted[0].get("audio_duration") == sent
    assert result.duration == sent


def ollama_prompts(monkeypatch: pytest.MonkeyPatch) -> list[str]:
    """Stand in for Ollama; return the prompts it is given."""
    prompts: list[str] = []

    def chat(
        self: OllamaClient, method: str, path: str, *, json_body: dict[str, Any]
    ) -> FakeResponse:
        prompts.append(json_body["messages"][1]["content"])
        return FakeResponse({"message": {"content": "[Verse]\nRain"}})

    monkeypatch.setattr(OllamaClient, "_request", chat)
    monkeypatch.setattr(OllamaClient, "resolve_model", lambda self: "m")
    return prompts


def test_lyrics_length_reaches_the_lyricist_only(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    server = FakeServer(GATEWAY)
    clients = connect(monkeypatch, server)
    prompts = ollama_prompts(monkeypatch)
    generate("topic", "rain", settings(), engine="yue2", lyrics_length="long")
    assert "exactly 14 lyric lines" in prompts[0]
    assert "audio_duration" not in server.submitted[0]
    # HeartMuLa takes minutes per song, plus loading and any queue.
    assert clients[0].timeout == 3600


def test_topic_on_instrumental_engine(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    server = FakeServer(GATEWAY)
    connect(monkeypatch, server)

    def no_lyrics(*args: Any, **kwargs: Any) -> LyricResult:
        raise AssertionError("lyrics were written for an instrumental engine")

    monkeypatch.setattr("canturia.core.lyrics", no_lyrics)
    result = generate(
        "topic",
        "rain on a tin roof",
        settings(),
        engine="stable-audio",
        style="soft piano",
        bpm=90,
        key_scale="C major",
    )
    body = server.submitted[0]
    assert body["model"] == "stable-audio"
    assert body["lyrics"] == "[Instrumental]"
    # This engine reads tempo and key from the prompt only.
    for part in ("rain on a tin roof", "soft piano", "90 BPM", "C major"):
        assert part in body["prompt"]
    assert result.style == "soft piano"

    _, sidecar = save_song(result, result.songs[0], out_dir=tmp_path)
    assert json.loads(sidecar.read_text("utf-8"))["attribution"] == POWERED_BY
    saved = list_songs(tmp_path)[0]
    assert saved["engine"] == "stable-audio"
    assert saved["attribution"] == POWERED_BY


def test_own_lyrics_are_not_dropped_for_instrumental_engine(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    reason = "Stable Audio 3 Medium makes instrumentals only."
    server = FakeServer(GATEWAY, reject=reason)
    connect(monkeypatch, server)
    with pytest.raises(AceStepError, match=reason):
        generate("lyrics", "my words", settings(), engine="stable-audio")
    assert server.submitted[0]["lyrics"] == "my words"


def test_song_records_the_engine_the_server_names(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    connect(monkeypatch, FakeServer(GATEWAY, made_by="yue2"))
    result = generate("lyrics", "hi", settings())
    _, sidecar = save_song(result, result.songs[0], out_dir=tmp_path)
    assert json.loads(sidecar.read_text("utf-8"))["engine"] == "yue2"


# --- CLI ------------------------------------------------------------------


@pytest.mark.parametrize("command", [[], ["topic"], ["describe"]])
def test_engine_flag(
    monkeypatch: pytest.MonkeyPatch, command: list[str]
) -> None:
    captured: dict[str, Any] = {}

    def fake_run(mode: str, text: str, **kwargs: Any) -> None:
        captured.update(kwargs)

    monkeypatch.setattr("canturia.cli._run_generate", fake_run)
    result = CliRunner().invoke(cli_app, [*command, "words", "--engine", "yue2"])
    assert result.exit_code == 0
    assert captured["engine"] == "yue2"


def test_cli_shows_gateway_rejection(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    monkeypatch.chdir(tmp_path)
    reason = "YuE2 needs [verse] tags."
    connect(monkeypatch, FakeServer(GATEWAY, reject=reason))
    result = CliRunner().invoke(
        cli_app, ["words", "--engine", "yue2", "--base-url", "http://ace"]
    )
    assert result.exit_code == 1
    assert reason in result.output


def test_cli_shows_attribution(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    monkeypatch.chdir(tmp_path)
    connect(monkeypatch, FakeServer(GATEWAY))
    result = CliRunner().invoke(
        cli_app,
        ["topic", "rain", "--engine", "stable-audio", "--base-url", "http://ace"],
    )
    assert result.exit_code == 0
    assert POWERED_BY in result.output


def run_health(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, models: dict[str, Any], engine: str
) -> str:
    config = tmp_path / "c.yaml"
    config.write_text(f"base_url: http://ace\nengine: {engine}\n")
    monkeypatch.delenv("CANTURIA_ENGINE", raising=False)
    monkeypatch.setattr("canturia.cli.lyricist_choices", lambda settings: [])
    monkeypatch.setattr("canturia.cli.console", Console(width=200))
    connect(monkeypatch, FakeServer(models))
    result = CliRunner().invoke(cli_app, ["health", "--config", str(config)])
    assert result.exit_code == 0
    return result.output


def test_health_lists_engines(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    output = run_health(monkeypatch, tmp_path, GATEWAY, "yue2")
    lines = {line.split()[0]: line for line in output.splitlines() if line.strip()}
    assert re.search(r"Default engine +yue2\n", re.sub(r" +\n", "\n", output))
    assert "YuE2 3B · not loaded · sets its own length" in lines["yue2"]
    assert "instrumental only · up to 380 s" in lines["stable-audio"]
    assert POWERED_BY in lines["stable-audio"]
    assert "not on this server" not in output


@pytest.mark.parametrize(
    ("models", "warning"),
    [(BARE, "(yue2) is not on this server"), ({}, "Could not list the song engines")],
)
def test_health_survives_missing_engines(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    models: dict[str, Any],
    warning: str,
) -> None:
    output = run_health(monkeypatch, tmp_path, models, "yue2")
    assert warning in output
    assert "Status" in output


# --- web API --------------------------------------------------------------


def web(server: FakeServer, tmp_path: Path, **config: Any) -> TestClient:
    return TestClient(
        create_app(
            {"base_url": "http://ace", **config},
            out_dir=tmp_path,
            client_factory=lambda: AceStepClient(
                "http://ace", session=server  # type: ignore[arg-type]
            ),
        )
    )


def test_engines_endpoint_with_gateway(tmp_path: Path) -> None:
    with web(FakeServer(GATEWAY), tmp_path, engine="yue2") as client:
        data = client.get("/api/engines").json()
        assert data["default"] == "yue2"
        assert [engine["id"] for engine in data["engines"]] == ENGINE_IDS
        assert data["engines"][1]["capabilities"]["sample_query"] is False
        assert data["engines"][1]["licence"] == "CC-BY-NC-4.0 (weights)"
        assert data["engines"][2]["max_duration"] == 380
        assert data["engines"][2]["attribution"] == POWERED_BY
        assert client.get("/api/models").json() == {
            "models": ["acestep-v15-turbo"]
        }


def test_engines_endpoint_with_bare_server(tmp_path: Path) -> None:
    with web(FakeServer(BARE), tmp_path) as client:
        assert client.get("/api/engines").json() == {
            "default": "acestep",
            "engines": [],
        }


def test_web_job_uses_engine_and_again_keeps_it(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    server = FakeServer(GATEWAY)
    connect(monkeypatch, server)
    with web(server, tmp_path) as client:

        def finish(job_id: str) -> dict[str, Any]:
            deadline = time.monotonic() + 5
            while time.monotonic() < deadline:
                job = client.get(f"/api/jobs/{job_id}").json()
                if job["status"] in ("done", "failed"):
                    return job
            raise AssertionError("job did not finish")

        posted = client.post(
            "/api/generate",
            json={"mode": "lyrics", "text": "hi", "engine": "yue2"},
        )
        song = finish(posted.json()["job_id"])["songs"][0]
        assert song["engine"] == "yue2"
        again = client.post(f"/api/songs/{song['id']}/again")
        assert finish(again.json()["job_id"])["status"] == "done"
    assert [body["model"] for body in server.submitted] == ["yue2", "yue2"]


def test_web_song_carries_attribution(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    server = FakeServer(GATEWAY, made_by="stable-audio")
    connect(monkeypatch, server)
    with web(server, tmp_path) as client:
        job_id = client.post(
            "/api/generate",
            json={"mode": "topic", "text": "rain", "engine": "stable-audio"},
        ).json()["job_id"]
        deadline = time.monotonic() + 5
        job: dict[str, Any] = {"status": "queued"}
        while job["status"] not in ("done", "failed"):
            assert time.monotonic() < deadline
            job = client.get(f"/api/jobs/{job_id}").json()
        song = job["songs"][0]
    assert song["engine"] == "stable-audio"
    assert song["attribution"] == POWERED_BY
    assert song["instrumental"] is True


def test_web_lyrics_length(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    server = FakeServer(GATEWAY)
    connect(monkeypatch, server)
    prompts = ollama_prompts(monkeypatch)
    with web(server, tmp_path) as client:
        lengths = client.get("/api/config").json()["lyrics_lengths"]
        assert [(item["key"], item["seconds"]) for item in lengths] == [
            ("short", 30), ("medium", 60), ("long", 120)
        ]

        def finish(path: str, body: dict[str, Any]) -> dict[str, Any]:
            job_id = client.post(path, json=body).json()["job_id"]
            deadline = time.monotonic() + 5
            while time.monotonic() < deadline:
                job = client.get(f"/api/jobs/{job_id}").json()
                if job["status"] in ("done", "failed"):
                    return job
            raise AssertionError("job did not finish")

        preview = finish("/api/lyrics", {"topic": "rain", "lyrics_length": "medium"})
        assert preview["status"] == "done"
        body = {"text": "rain", "engine": "yue2", "lyrics_length": "long"}
        song = finish("/api/generate", body)["songs"][0]
        finish(f"/api/songs/{song['id']}/again", {})
        assert client.post(
            "/api/generate", json={**body, "lyrics_length": "epic"}
        ).status_code == 422
    asked = [p.split("exactly ")[1].split(" lyric")[0] for p in prompts]
    assert asked == ["6", "14", "14"]
    assert all("audio_duration" not in sent for sent in server.submitted)
