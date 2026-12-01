from __future__ import annotations

import json
import os
import re
import subprocess
import sys
from pathlib import Path
from typing import Any, cast

import httpx
import pytest

from polaris.config import ProviderSpec
from polaris.providers.base import (
    Message,
    ProviderAuthenticationError,
    ProviderConfig,
    ProviderConfigurationError,
    ProviderProtocolError,
)
from polaris.providers.mlx import MLXLocalProvider, ProviderProbe, is_loopback_url
from polaris.providers.presets import (
    LOCAL_PROVIDER_PRESETS,
    ProviderPreset,
    get_preset,
    list_presets,
    preset_to_provider_dict,
)

REPO_ROOT = Path(__file__).resolve().parents[2]
BENCH_SCRIPT = REPO_ROOT / "scripts" / "benchmarks" / "bench_local_llm.py"


def _mlx_config(
    *,
    model: str = "mlx-community/Qwen2.5-7B-Instruct-4bit",
    base_url: str = "http://127.0.0.1:8080/v1",
) -> ProviderConfig:
    return ProviderConfig(
        model=model,
        base_url=base_url,
        api_mode="chat_completions",
        timeout_seconds=15.0,
    )


@pytest.mark.parametrize(
    "url",
    [
        "http://127.0.0.1:8080",
        "http://127.0.0.1:8080/v1",
        "https://127.0.0.1:8443/v1/",
        "http://127.0.0.2:8080/v1",
        "http://[::1]:8080/v1",
        "http://localhost:8080",
        "http://localhost.:8080/v1",
        "http://mlx.localhost:8080/v1",
        "http://a.b.localhost:8080",
        "HTTP://LOCALHOST:11434",
    ],
)
def test_is_loopback_url_accepts_valid_loopback_urls(url: str) -> None:
    assert is_loopback_url(url) is True


@pytest.mark.parametrize(
    "url",
    [
        "",
        "   ",
        " http://127.0.0.1:8080",
        "http://127.0.0.1:8080\n",
        "ftp://127.0.0.1:8080",
        "file:///etc/passwd",
        "http:///v1",
        "http://:8080/v1",
        "http://user:secret@127.0.0.1:8080/v1",
        "http://@127.0.0.1:8080/v1",
        "http://127.0.0.1:8080/v1?token=abc",
        "http://127.0.0.1:8080/v1#frag",
        "http://127.0.0.1:8080?",
        "http://127.0.0.1:8080#",
        "http://localhost\\@evil.example",
        "http://127.0.0.1:99999/v1",
        "http://127.0.0.1:abc/v1",
        "http://127.0.0.1:0/v1",
        "http://.:8080/v1",
        "http://localhost..:8080/v1",
        "http://.localhost:8080/v1",
        "http://a..localhost:8080/v1",
        "http://-bad.localhost:8080/v1",
        "http://0.0.0.0:8080/v1",
        "http://10.0.0.1:8080/v1",
        "http://192.168.1.5:8080/v1",
        "http://169.254.169.254/v1",
        "http://8.8.8.8:8080/v1",
        "https://api.openai.com/v1",
        "http://localhost.evil.com:8080/v1",
        "http://notlocalhost:8080/v1",
        "http://2130706433:8080/v1",
    ],
)
def test_is_loopback_url_rejects_non_loopback_and_malformed_urls(url: str) -> None:
    assert is_loopback_url(url) is False


def test_is_loopback_url_rejects_non_string() -> None:
    assert is_loopback_url(cast(Any, 123)) is False


def test_mlx_provider_init_guards_fail_closed() -> None:
    with pytest.raises(TypeError, match="ProviderConfig"):
        MLXLocalProvider(cast(Any, "bad"))

    with pytest.raises(ProviderConfigurationError) as non_loopback:
        MLXLocalProvider(_mlx_config(base_url="https://api.openai.com/v1"))
    assert "loopback" in str(non_loopback.value)

    with pytest.raises(ProviderConfigurationError) as with_creds:
        MLXLocalProvider(_mlx_config(base_url="http://user:topsecret@127.0.0.1:8080/v1"))
    assert "topsecret" not in str(with_creds.value)

    with pytest.raises(ProviderConfigurationError, match="not both"):
        MLXLocalProvider(
            _mlx_config(),
            client=httpx.AsyncClient(trust_env=False),
            transport=httpx.MockTransport(lambda req: httpx.Response(200)),
        )

    with pytest.raises(ProviderConfigurationError, match="trust_env=False"):
        MLXLocalProvider(_mlx_config(), client=httpx.AsyncClient(trust_env=True))


@pytest.mark.asyncio
async def test_mlx_provider_enforces_trust_env_false_and_accepts_safe_client(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("HTTP_PROXY", "http://proxy.invalid:8080")
    monkeypatch.setenv("HTTPS_PROXY", "http://proxy.invalid:8080")

    transport = httpx.MockTransport(
        lambda req: httpx.Response(
            200,
            json={"data": [{"id": "mlx-community/Qwen2.5-7B-Instruct-4bit"}]},
        )
    )
    provider = MLXLocalProvider(_mlx_config(), transport=transport)
    assert provider._client.trust_env is False
    probe = await provider.probe()
    assert probe == ProviderProbe(
        ok=True,
        endpoint="http://127.0.0.1:8080/v1",
        model="mlx-community/Qwen2.5-7B-Instruct-4bit",
        model_available=True,
        models=("mlx-community/Qwen2.5-7B-Instruct-4bit",),
        error=None,
    )
    assert "error" not in probe.to_dict()
    await provider.aclose()

    explicit_client = httpx.AsyncClient(transport=transport, trust_env=False)
    provider_with_client = MLXLocalProvider(_mlx_config(), client=explicit_client)
    assert provider_with_client._client is explicit_client
    assert (await provider_with_client.doctor())["backend"] == "mlx_local"
    await provider_with_client.aclose()


@pytest.mark.asyncio
async def test_mlx_probe_handles_v1_and_root_urls_and_fallback() -> None:
    seen_paths: list[str] = []

    def v1_handler(request: httpx.Request) -> httpx.Response:
        seen_paths.append(request.url.path)
        if request.url.path == "/v1/models":
            return httpx.Response(
                200,
                json={"data": [{"id": "mlx-community/Qwen2.5-7B-Instruct-4bit"}]},
            )
        if request.url.path == "/v1/chat/completions":
            return httpx.Response(
                200,
                json={
                    "id": "cmpl-1",
                    "model": "mlx-community/Qwen2.5-7B-Instruct-4bit",
                    "choices": [
                        {
                            "finish_reason": "stop",
                            "message": {"role": "assistant", "content": "ok"},
                        }
                    ],
                    "usage": {"prompt_tokens": 5, "completion_tokens": 2, "total_tokens": 7},
                },
            )
        return httpx.Response(404)

    root_provider = MLXLocalProvider(
        _mlx_config(base_url="http://127.0.0.1:8080"),
        transport=httpx.MockTransport(v1_handler),
    )
    probe = await root_provider.probe()
    assert probe.ok is True
    assert probe.model_available is True
    assert probe.endpoint == "http://127.0.0.1:8080"
    result = await root_provider.complete([Message("user", "ping")])
    assert result.content == "ok"
    assert seen_paths == ["/v1/models", "/v1/chat/completions"]
    await root_provider.aclose()

    fallback_paths: list[str] = []

    def fallback_handler(request: httpx.Request) -> httpx.Response:
        fallback_paths.append(request.url.path)
        if request.url.path == "/v1/models":
            return httpx.Response(404)
        if request.url.path == "/models":
            return httpx.Response(
                200,
                json={"data": [{"id": "mlx-community/Qwen2.5-7B-Instruct-4bit"}]},
            )
        return httpx.Response(404)

    fallback_provider = MLXLocalProvider(
        _mlx_config(base_url="http://127.0.0.1:8080"),
        transport=httpx.MockTransport(fallback_handler),
    )
    fallback_probe = await fallback_provider.probe()
    assert fallback_probe.ok is True
    assert fallback_paths == ["/v1/models", "/models"]
    await fallback_provider.aclose()


@pytest.mark.asyncio
async def test_mlx_probe_missing_model_unreachable_and_protocol_errors() -> None:
    missing_non_empty = MLXLocalProvider(
        _mlx_config(),
        transport=httpx.MockTransport(
            lambda req: httpx.Response(200, json={"data": [{"id": "other-model"}]})
        ),
    )
    probe_missing = await missing_non_empty.probe()
    assert probe_missing.ok is False
    assert probe_missing.model_available is False
    assert probe_missing.models == ("other-model",)
    assert probe_missing.error is not None and "other-model" in probe_missing.error
    doctor_missing = await missing_non_empty.doctor()
    assert doctor_missing["ok"] is False
    assert "error" in doctor_missing
    await missing_non_empty.aclose()

    missing_empty = MLXLocalProvider(
        _mlx_config(),
        transport=httpx.MockTransport(lambda req: httpx.Response(200, json={"data": []})),
    )
    probe_empty = await missing_empty.probe()
    assert probe_empty.ok is False
    assert probe_empty.error is not None and "none" in probe_empty.error
    await missing_empty.aclose()

    def connect_fail(request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError("connection refused", request=request)

    unreachable = MLXLocalProvider(
        _mlx_config(),
        transport=httpx.MockTransport(connect_fail),
    )
    probe_unreachable = await unreachable.probe()
    assert probe_unreachable.ok is False
    assert probe_unreachable.model_available is False
    assert probe_unreachable.models == ()
    assert probe_unreachable.error is not None
    assert "unreachable" in probe_unreachable.error
    assert "mlx_lm.server" in probe_unreachable.error
    await unreachable.aclose()

    bad_status = MLXLocalProvider(
        _mlx_config(),
        transport=httpx.MockTransport(lambda req: httpx.Response(500)),
    )
    probe_500 = await bad_status.probe()
    assert probe_500.ok is False
    assert probe_500.error is not None and "500" in probe_500.error
    await bad_status.aclose()

    bad_json = MLXLocalProvider(
        _mlx_config(),
        transport=httpx.MockTransport(lambda req: httpx.Response(200, content=b"{invalid")),
    )
    with pytest.raises(ProviderProtocolError, match="invalid JSON"):
        await bad_json.list_models()
    await bad_json.aclose()

    non_object_json = MLXLocalProvider(
        _mlx_config(),
        transport=httpx.MockTransport(lambda req: httpx.Response(200, json=[1, 2])),
    )
    with pytest.raises(ProviderProtocolError, match="invalid JSON object"):
        await non_object_json.list_models()
    await non_object_json.aclose()

    bad_data_field = MLXLocalProvider(
        _mlx_config(),
        transport=httpx.MockTransport(lambda req: httpx.Response(200, json={"data": "nope"})),
    )
    with pytest.raises(ProviderProtocolError, match="invalid data"):
        await bad_data_field.list_models()
    await bad_data_field.aclose()


@pytest.mark.asyncio
async def test_mlx_provider_header_provider_error_handling() -> None:
    bad_headers = MLXLocalProvider(
        _mlx_config(),
        transport=httpx.MockTransport(lambda req: httpx.Response(200, json={"data": []})),
        header_provider=cast(Any, lambda: "not-a-mapping"),
    )
    with pytest.raises(ProviderConfigurationError, match="invalid headers"):
        await bad_headers.list_models()
    await bad_headers.aclose()

    def failing_auth() -> dict[str, str]:
        raise RuntimeError("keychain unavailable")

    auth_boom = MLXLocalProvider(
        _mlx_config(),
        transport=httpx.MockTransport(lambda req: httpx.Response(200, json={"data": []})),
        header_provider=failing_auth,
    )
    with pytest.raises(ProviderAuthenticationError, match="RuntimeError"):
        await auth_boom.list_models()
    await auth_boom.aclose()


def test_presets_catalog_lookup_filtering_and_overrides() -> None:
    expected_names = {
        "ollama-llama3.2",
        "ollama-qwen2.5-coder",
        "ollama-mlx-qwen2.5",
        "mlx-qwen2.5-7b",
        "mlx-llama3.2-3b",
        "mlx-deepseek-r1-8b",
    }
    assert set(LOCAL_PROVIDER_PRESETS) == expected_names
    assert len(list_presets()) == 6
    assert {p.name for p in list_presets("ollama")} == {
        "ollama-llama3.2",
        "ollama-qwen2.5-coder",
        "ollama-mlx-qwen2.5",
    }
    assert {p.name for p in list_presets("MLX")} == {
        "mlx-qwen2.5-7b",
        "mlx-llama3.2-3b",
        "mlx-deepseek-r1-8b",
    }

    for preset in list_presets():
        assert is_loopback_url(preset.base_url)
        if preset.family == "mlx":
            assert preset.kind == "mlx_local"
            assert preset.apple_silicon_only is True
        else:
            assert preset.kind == "ollama"

    metal_preset = get_preset("ollama-mlx-qwen2.5")
    assert metal_preset.model == "qwen2.5:7b"
    assert "Apple Silicon" in metal_preset.description
    assert "Metal" in metal_preset.description

    assert get_preset("  MLX-QWEN2.5-7B ") == LOCAL_PROVIDER_PRESETS["mlx-qwen2.5-7b"]
    assert get_preset("mlx-qwen2.5") == LOCAL_PROVIDER_PRESETS["mlx-qwen2.5-7b"]

    with pytest.raises(ValueError, match="non-empty"):
        get_preset("   ")
    with pytest.raises(KeyError, match="unknown local provider preset"):
        get_preset("does-not-exist")
    with pytest.raises(ValueError, match="ollama"):
        list_presets("")
    with pytest.raises(ValueError, match="unknown preset family"):
        list_presets("foundry")

    ollama_dict = preset_to_provider_dict(get_preset("ollama-llama3.2"))
    validated = ProviderSpec.model_validate(ollama_dict)
    assert validated.kind == "ollama"
    assert validated.model == "llama3.2"

    overridden = preset_to_provider_dict(
        get_preset("mlx-qwen2.5-7b"),
        model_override="  mlx-community/Custom-Model  ",
        base_url_override="http://127.0.0.1:9090/v1",
    )
    assert overridden["model"] == "mlx-community/Custom-Model"
    assert overridden["base_url"] == "http://127.0.0.1:9090/v1"
    assert overridden["kind"] == "mlx_local"

    no_alias_preset = ProviderPreset(
        name="custom-local",
        kind="mlx_local",
        model="local-model",
        base_url="http://127.0.0.1:8080/v1",
        family="mlx",
        apple_silicon_only=True,
        timeout_seconds=45,
        aliases=(),
    )
    assert no_alias_preset.timeout_seconds == 45.0
    no_alias_dict = preset_to_provider_dict(no_alias_preset)
    assert "aliases" not in no_alias_dict

    with pytest.raises(TypeError, match="ProviderPreset"):
        preset_to_provider_dict(cast(Any, {}))
    with pytest.raises(ValueError, match="model_override"):
        preset_to_provider_dict(get_preset("mlx-qwen2.5-7b"), model_override="   ")
    with pytest.raises(ValueError, match="loopback"):
        preset_to_provider_dict(
            get_preset("mlx-qwen2.5-7b"),
            base_url_override="https://evil.example/v1",
        )


@pytest.mark.parametrize(
    ("kwargs", "exc_type"),
    [
        ({"name": "  "}, ValueError),
        ({"kind": "openai_compatible"}, ValueError),
        ({"model": ""}, ValueError),
        ({"base_url": "https://api.example.com/v1"}, ValueError),
        ({"api_mode": "invalid"}, ValueError),
        ({"description": 123}, TypeError),
        ({"family": "cloud"}, ValueError),
        ({"apple_silicon_only": "yes"}, TypeError),
        ({"timeout_seconds": 0}, ValueError),
        ({"timeout_seconds": True}, ValueError),
        ({"aliases": ["not-a-tuple"]}, ValueError),
        ({"aliases": ("",)}, ValueError),
        ({"aliases": ("dup", "DUP")}, ValueError),
        ({"aliases": ("test-preset",)}, ValueError),
    ],
)
def test_provider_preset_validation_edges(
    kwargs: dict[str, Any], exc_type: type[Exception]
) -> None:
    base: dict[str, Any] = {
        "name": "test-preset",
        "kind": "mlx_local",
        "model": "test-model",
        "base_url": "http://127.0.0.1:8080/v1",
        "api_mode": "chat_completions",
        "description": "test",
        "family": "mlx",
        "apple_silicon_only": True,
        "timeout_seconds": 30.0,
        "aliases": ("alt",),
    }
    base.update(kwargs)
    with pytest.raises(exc_type):
        ProviderPreset(**base)


@pytest.mark.parametrize(
    "filename",
    [
        "examples/config.mlx-local.json",
        "examples/config.ollama-mlx-hybrid.json",
    ],
)
def test_example_configs_are_valid_secret_free_and_loopback_only(filename: str) -> None:
    path = REPO_ROOT / filename
    raw_text = path.read_text(encoding="utf-8")
    data = json.loads(raw_text)

    assert data["data_dir"] == "/ABSOLUTE/PATH/TO/POLARIS_HOME"
    assert data["tools"]["roots"] == ["/ABSOLUTE/PATH/TO/WORKSPACE"]
    assert data["tools"]["allow_private_http"] is False
    assert data["offline"]["enabled"] is True
    assert data["offline"]["allow_private_ips"] is False
    assert data["daemon"]["host"] == "127.0.0.1"

    providers = data["providers"]
    assert providers
    for spec in providers.values():
        assert is_loopback_url(spec["base_url"])
        assert "api_key" not in spec
        assert "api_key_env" not in spec
        assert spec["headers"] == {}
        if spec["kind"] == "ollama":
            ProviderSpec.model_validate(spec)

    known_providers = set(providers)
    for worker in data["workers"]:
        assert worker["provider"] in known_providers
    assert data["verifier"] in known_providers
    assert data["synthesizer"] in known_providers


def test_mlx_benchmark_doc_links_resolve_and_contains_no_fabricated_numbers() -> None:
    doc_path = REPO_ROOT / "docs" / "providers" / "mlx-benchmark.md"
    content = doc_path.read_text(encoding="utf-8")
    assert "zero fabricated numbers" in content.lower()
    assert "SYNTHETIC HARNESS TEST — NOT REAL MODEL PERFORMANCE" in content

    links = re.findall(r"\[[^\]]+\]\(([^)]+)\)", content)
    assert links
    for target in links:
        if target.startswith(("http://", "https://", "#")):
            continue
        resolved = (doc_path.parent / target).resolve()
        assert resolved.exists(), f"broken relative link {target!r} -> {resolved}"


def test_bench_local_llm_mock_server_mlx_end_to_end(tmp_path: Path) -> None:
    output_json = tmp_path / "mlx_bench.json"
    completed = subprocess.run(
        [
            sys.executable,
            str(BENCH_SCRIPT),
            "--mock-server",
            "--preset",
            "mlx-qwen2.5-7b",
            "--runs",
            "2",
            "--max-tokens",
            "16",
            "--output-json",
            str(output_json),
            "--markdown",
        ],
        capture_output=True,
        text=True,
        timeout=30,
        check=False,
    )
    assert completed.returncode == 0, completed.stderr
    assert "SYNTHETIC HARNESS TEST — NOT REAL MODEL PERFORMANCE" in completed.stdout
    assert "| Metric | Mean | Median | P95 |" in completed.stdout

    report = json.loads(output_json.read_text(encoding="utf-8"))
    assert report["schema"] == "polaris.benchmark.local_llm.v1"
    assert report["synthetic_harness_test"] is True
    assert report["notice"] == "SYNTHETIC HARNESS TEST — NOT REAL MODEL PERFORMANCE"
    assert report["target"]["preset"] == "mlx-qwen2.5-7b"
    assert report["target"]["kind"] == "mlx_local"
    assert is_loopback_url(report["target"]["base_url"])
    assert report["host"]["machine"]
    assert report["host"]["python_version"]
    assert len(report["runs"]) == 2
    for run in report["runs"]:
        assert run["ttft_ms"] > 0
        assert run["latency_ms"] >= run["ttft_ms"]
        assert run["prompt_tokens"] == 18
        assert run["completion_tokens"] == 12
        assert run["prompt_tok_per_s"] > 0
        assert run["generation_tok_per_s"] > 0
    for key in ("ttft_ms", "latency_ms", "prompt_tok_per_s", "generation_tok_per_s"):
        stats = report["summary"][key]
        assert set(stats) == {"mean", "median", "p95"}
        assert stats["mean"] > 0


def test_bench_local_llm_mock_server_ollama_and_rss_and_loopback_guard(tmp_path: Path) -> None:
    output_json = tmp_path / "ollama_bench.json"
    completed = subprocess.run(
        [
            sys.executable,
            str(BENCH_SCRIPT),
            "--mock-server",
            "--preset",
            "ollama-llama3.2",
            "--runs",
            "2",
            "--server-pid",
            str(os.getpid()),
            "--output-json",
            str(output_json),
        ],
        capture_output=True,
        text=True,
        timeout=30,
        check=False,
    )
    assert completed.returncode == 0, completed.stderr
    assert "SYNTHETIC HARNESS TEST — NOT REAL MODEL PERFORMANCE" in completed.stdout

    report = json.loads(output_json.read_text(encoding="utf-8"))
    assert report["synthetic_harness_test"] is True
    assert report["target"]["kind"] == "ollama"
    assert report["runs"][0]["timing_source"] == "ollama_server_timing+monotonic"
    assert report["summary"]["server_rss_mib"] is not None
    assert report["summary"]["server_rss_mib"]["mean"] > 0

    rejected = subprocess.run(
        [
            sys.executable,
            str(BENCH_SCRIPT),
            "--kind",
            "mlx_local",
            "--base-url",
            "https://api.openai.com/v1",
            "--model",
            "gpt-4o-mini",
        ],
        capture_output=True,
        text=True,
        timeout=15,
        check=False,
    )
    assert rejected.returncode == 2
    assert "non-loopback" in rejected.stderr.lower()
