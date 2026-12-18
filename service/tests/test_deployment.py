"""Run the release scripts with isolated fake registry, API and Docker commands."""

import os
import shutil
import subprocess
import sys
from pathlib import Path

import pytest


SERVICE = Path(__file__).resolve().parents[1]
SHA = "a" * 40


@pytest.fixture
def host(tmp_path):
    tools = tmp_path / "bin"
    tools.mkdir()
    for name, script in {
        "docker": """
            echo "docker $* tag=$MOBILEGYM_IMAGE_TAG" >> "$TRACE"
            case "$*" in
              "login "*) cat >/dev/null ;;
              *"ps -q api") echo api ;;
              *"ps -q web") echo web ;;
              inspect*Config.Image*) echo "repo-$4:$OLD healthy" ;;
              inspect*) echo "sha256:$4-old-image" ;;
            esac
        """,
        "curl": """
            echo "curl $*" >> "$TRACE"
            case "$*" in
              *compare*) printf '{"merge_base_commit":{"sha":"%s"}}' "$BASE" ;;
              *POST*) cat >/dev/null
                 [ "$BUSY" != offline ] || exit 22
                 printf '{"active":%s,"opening":0,"closing":0,"failed_cleanup":0}' "$BUSY" ;;
              *DELETE*) cat >/dev/null ;;
              *health*) printf '{"commit":"%s","status":"ok"}' "$HEALTH" ;;
            esac
        """,
    }.items():
        tool = tools / name
        tool.write_text("#!/bin/sh\nset -e\n" + script)
        tool.chmod(0o700)
    trace = tmp_path / "trace"
    env = dict(PATH=f"{tools}:{os.environ['PATH']}", TRACE=str(trace),
               MOBILEGYM_API_KEY="test", MOBILEGYM_DEPLOY_KEY="release",
               MOBILEGYM_IMAGE_PREFIX="repo", MOBILEGYM_IMAGE_TAG=SHA,
               MOBILEGYM_DRAIN_TIMEOUT_SEC="0", OLD="latest", BASE=SHA, HEALTH=SHA, BUSY="0")

    def run(script=SERVICE / "deploy.sh", **updates):
        trace.write_text("")
        result = subprocess.run(["bash", str(script)], cwd=tmp_path, env={**env, **updates},
                                input=f"{SHA}\nactor\nplaceholder\n", capture_output=True, text=True, timeout=10)
        return result.returncode, trace.read_text()

    return run


@pytest.mark.parametrize("busy", ["1", "offline"])
def test_failed_drain_resumes_without_replacing(host, busy):
    code, log = host(BUSY=busy)
    assert code and "DELETE" in log and " up " not in log


def test_host_recovery_can_replace_unreachable_api(host):
    code, log = host(BUSY="offline", MOBILEGYM_FORCE_DEPLOY="1")
    assert code == 0 and " up " in log and "POST" not in log


def test_healthy_revision_skips_drain_and_pull(host):
    code, log = host(OLD=SHA)
    assert code == 0 and "POST" not in log and " pull " not in log and " up " not in log


def test_wrong_commit_restores_original_image_ids(host):
    code, log = host(HEALTH="wrong")
    assert code and log.count(" up ") == 2
    assert "image tag sha256:api-old-image" in log and "image tag sha256:web-old-image" in log
    assert "tag=latest" not in log.splitlines()[-1]


@pytest.mark.skipif(sys.platform != "linux", reason="host receiver requires Linux flock and GNU mv")
def test_receiver_checks_ancestry_and_only_switches_after_success(host, tmp_path):
    scripts = tmp_path / "host/service"
    scripts.mkdir(parents=True)
    for name in ("deploy.sh", "compose.yaml", "compose.host.yaml"):
        shutil.copy(SERVICE / name, scripts)
    receiver = tmp_path / "receiver"
    receiver.write_text((SERVICE / "receive-release.sh").read_text().replace(
        "/data/mobilegym", str(tmp_path)).replace("/run/mobilegym-registry", str(tmp_path / "registry")))
    config = tmp_path / "service.env"
    config.write_text("MOBILEGYM_CAPACITY=10\n")
    code, log = host(receiver, BASE="b" * 40)
    assert code and "login" not in log
    code, log = host(receiver, BUSY="1", MOBILEGYM_FORCE_DEPLOY="1")
    assert code and "DELETE" in log and not (tmp_path / "current").exists()
    assert config.read_text() == "MOBILEGYM_CAPACITY=10\n"
    code, log = host(receiver)
    assert code == 0 and (tmp_path / "current").resolve() == tmp_path / "releases" / SHA
    assert f"MOBILEGYM_IMAGE_TAG={SHA}" in config.read_text()
    assert "MOBILEGYM_CAPACITY=10" in config.read_text()
